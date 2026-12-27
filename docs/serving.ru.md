# Serve: `ServerPolicy`, accept-loop, фоновые задачи

[English](serving.md) | **Русский**

Эта страница про то, что происходит **вокруг** `Router`, когда он уже есть:
биндинг сокета и accept-loop, ручки, делающие этот цикл
production-пригодным (keep-alive, дедлайны, лимиты тела, admission
control), streaming/SSE-ответы и отложенная работа в духе FastAPI'шного
`BackgroundTasks`.

Исходник: [`src/net/serve.nv`](../src/net/serve.nv),
[`src/net/config.nv`](../src/net/config.nv), [`src/net/servernet.nv`](../src/net/servernet.nv),
[`src/serve/serve.nv`](../src/serve/serve.nv), [`src/background.nv`](../src/background.nv).

---

## Содержание

- [Слои: `polaris.net` vs `polaris.serve`](#слои-polarisnet-vs-polarisserve)
- [`ServerPolicy`](#serverpolicy)
- [Запуск accept-loop](#запуск-accept-loop)
- [HTTPS](#https)
- [Streaming и SSE](#streaming-и-sse)
- [Фоновые задачи](#фоновые-задачи)
- [Эффект `Log`](#эффект-log)
- [Связанные документы](#связанные-документы)

---

## Слои: `polaris.net` vs `polaris.serve`

Слой провода (`polaris.net` — accept-loop, keep-alive, дедлайны, лимит
размера тела, chunked-декод) **никогда** не импортирует `Router`/маршрутизацию
(нижний слой не зависит от верхнего) — `serve`/`serve_connection`/
`handle_connection` там принимают голый byte-level callback
`fn([]u8) -> ServerResponse`. `polaris.serve.serve_router`/
`.handle_connection_router` — тонкие обёртки, принимающие `Router`
напрямую, которые почти любое приложение вызывает на практике — те же, что
используются повсюду в этом наборе доков.

## `ServerPolicy`

```nova
test "serving: ServerPolicy documented defaults + fluent tuning" {
    ro p = ServerPolicy.new()
    assert(p.max_inflight() == 16)
    assert(p.reject_with_503() == true)
    assert(p.max_requests_per_conn() == 100)
    assert(p.max_body_bytes() == 1048576)

    mut q = ServerPolicy.new()
    q.max_inflight(64).max_body_bytes(4 * 1024 * 1024)
    assert(q.max_inflight() == 64)
    assert(q.max_body_bytes() == 4194304)
}
```

Каждая ручка accept-loop/соединения живёт на одном fluent value-record:

| Ручка | По умолчанию | Значение |
|---|---|---|
| `max_inflight` | 16 | сколько соединений обрабатывается одновременно, прежде чем admission начнёт отклонять |
| `reject_with_503` | `true` | сверх-лимитный accept получает настоящий `503` (вместо голого close) |
| `max_requests_per_conn` | 100 | сколько запросов обслуживается на одном keep-alive соединении, прежде чем принудительный `Connection: close` |
| `handshake_deadline` | 5 с | время рукопожатия TLS |
| `write_idle_timeout` | отключён | Время ожидания одной записи TLS в сокет |
| `max_header_bytes` | 65536 | строка запроса и заголовки с завершающим CRLF, превышение даёт 431 |
| `header_deadline` / `read_deadline` | 5с / 5с | защита от slowloris — блок заголовков / чтение тела, у каждого своё окно |
| `idle_deadline` | 60с | как долго открытое keep-alive соединение может простаивать |
| `max_body_bytes` | 1 МиБ | лимит тела запроса — превышение это `413`, никогда неограниченный рост буфера |
| `max_multipart_parts`/`_part_size`/`_total_bytes` | 256 / 8 МиБ / 32 МиБ | прокидывается в `Multipart.from_request`, см. [handlers-response.md](handlers-response.ru.md#multipartform-data) |
| `panic_response` | `InternalError500` | чем отвечает пойманная паника обработчика |

У каждого поля есть геттер `@x()` и fluent-сеттер `mut @x(v) -> @` —
сцепляйте несколько на одной `mut`-переменной, как делает `q` выше.

## Запуск accept-loop

```nova
fn serving_main(consume listener TcpListener, consume single TcpStream, app Router) Net Time Detach -> () {
    serve_router(listener, app, ServerPolicy.new())
    ro _ = handle_connection_router(single, app)
}
```

- **`serve_router(listener, router, policy)`** — переиспользуемый
  accept-loop: биндим один раз, `detach`-аем fiber на каждое принятое
  соединение (bounded-конкурентно, не последовательно; admission-gate по
  `max_inflight` через `Semaphore`), каждое соединение циклически читает
  governed-запросы (дедлайны/лимит тела/chunked-декод из `ServerPolicy`
  уже применены) и обслуживает их keep-alive. Временная ошибка `accept()`
  ненадолго откатывается назад и продолжает цикл, вместо того чтобы
  положить весь сервер; сверх-лимитный accept опционально отвечает
  настоящим `503` (`policy.reject_with_503()`). Нужны `Net`, `Time` (для
  дедлайнов) и `Detach` (спавнит orphan-фиберы на соединение).
- **`handle_connection_router(stream, router)`** — одноразово,
  `Connection: close`, один запрос на уже принятое соединение. Без
  keep-alive/дедлайнов/policy — низкоуровневый строительный блок, из
  которого построен `serve_router`; полезен, когда accept-loop уже ведёте
  сами (тестовый harness, встраивающий хост).

Пойманная паника обработчика отвечается согласно `policy.panic_response()`
(по умолчанию `InternalError500` — честный `500`, соединение остаётся
живым для *следующего* запроса, если обе стороны договорились о
keep-alive) и логируется через ambient [эффект `Log`](#эффект-log)
(по умолчанию stdout, перенаправляемо в тестах — см. ниже).

См. [`overview.md`](overview.ru.md#минимальный-сервер) для минимального
end-to-end `main()`, который сокращённо описывает doc-comment этой функции.

## HTTPS

При сборке на Oracle 0.1.17 добавьте эти строки в раздел `[dependencies]`
файла `nova.toml` приложения даже для обычного HTTP-сервера. Прямые
зависимости нужны для линковки нативных функций TLS и сжатия.

```toml
tls = { git = "https://github.com/nv-lang/nova-tls", version = ">=0.3.4, <0.4.0" }
compress = { git = "https://github.com/nv-lang/nova-compress", version = "0.2" }
```

Вызов из функции с эффектами `Net Time Detach` передаёт серверу уже
привязанный `TcpListener`. Подготовьте `tls_cfg` типа `tls.ServerConfig`,
маршрутизатор `app` и токен `stop` типа `CancelToken`.

```nova
import polaris.serve.{serve_router_tls}
import polaris.net.{ServerPolicy}
import std.time.duration

mut policy = ServerPolicy.new()
policy.max_inflight(32)
policy.handshake_deadline(5.to_seconds())
policy.max_header_bytes(65536)
policy.max_body_bytes(33554432)
policy.read_deadline(10.to_seconds())
policy.idle_deadline(30.to_seconds())
policy.max_requests_per_conn(100)
serve_router_tls(listener, tls_cfg, app, policy, stop: Some(stop))
```

При отмене ожидающего чтения рантайм закрывает TCP. Если срок истёк
внутри `Net.read`, сервер освобождает TLS без дальнейшей записи. Отсутствие
`close_notify` указывает на возможный обрыв. Принимать можно только
полностью полученное по правилам HTTP сообщение. Ответ 408
в этом случае не гарантируется. Неполный запрос не попадает в обработчик.

Единый абсолютный срок рукопожатия охватывает чтение и запись. Он
заканчивается до обработки HTTP. При штатном закрытии сервер даёт одну
секунду на отправку `close_notify`. После отмены повторной записи нет.
Ответ и завершение TLS выполняет один файбер. Этот срок не ограничивает
потоковую передачу ответа.

Слот занят от начала рукопожатия до закрытия соединения. При перегрузке
сервер закрывает TCP до TLS. Ответ 503 открытым текстом не отправляется.
Отмена `stop` останавливает приём и даёт текущим соединениям время
`graceful_drain`, как в `serve_router`.

Укажите в ALPN только HTTP/1.1 или оставьте список пустым. Запросы
обрабатываются последовательно. Для одного запроса установите
`max_requests_per_conn(1)`. Срок простоя действует до первого байта,
затем начинаются отдельные сроки чтения заголовков и тела. Лимит тела
в примере равен 32 МиБ после декодирования chunked. Потоковые ответы
`StreamBody` передаются по частям. Передача сокета в TCP upgrade
недоступна. Прежняя `serve_tls(addr, tls_cfg, app)` сохраняет режим
одного запроса на соединение.

Вызов `policy.write_idle_timeout(5.to_seconds())` ограничивает время каждой
записи HTTPS-ответа в сокет. После успешной записи очередная порция получает
новый срок. Ограничение охватывает промежуточные ответы, заголовки, блоки
тела и завершающий блок. Ожидание данных от поставщика потока в срок не входит.
По истечении срока сервер обрывает соединение без повторной записи и без
отправки уведомления TLS. Нулевое или отрицательное значение отключает лимит.
Обычный HTTP работает по-прежнему.

### Ротация сертификата и ключа

Функция `serve_router_tls_with_config` позволяет заменить пару без повторной
привязки сокета. Сервер вызывает `current` один раз после допуска соединения
и до рукопожатия. При перегрузке отклонённое соединение не вызывает поставщика.
Действующие сессии сохраняют настройки, в том числе для последующих запросов
по тому же соединению.

Подготовьте `ro current = current_pair(pairs)` до запуска серверных файберов.
Два слушателя могут читать общий источник. Каждому нужен свой `CancelToken`,
поскольку токен привязывается только к одной активной области. Лимит соединений
у каждого слушателя свой.

Поставщик работает в файбере соединения. Вынесите ввод-вывод за его пределы.
До вызова `pairs.install(cert, key)` у изменяемого источника проверьте новую
пару в приложении. Если проверка не прошла, сохраните прежнюю пару. В примере
оба буфера копируются под одной блокировкой, которая снимается до рукопожатия.

```nova
import std.net.{TcpListener}
import std.runtime.sync.{Mutex}
import tls.{ServerConfig}
import polaris.{Router}
import polaris.net.{ServerPolicy}
import polaris.serve.{serve_router_tls_with_config}

#share
type PairSource priv {
    ro lock Mutex
    #guarded_by(lock) mut cert []u8
    #guarded_by(lock) mut key []u8
}

fn PairSource.new(cert []u8, key []u8) -> PairSource => {
    lock: Mutex.new(), cert: cert.clone(), key: key.clone()
}

fn PairSource mut @install(cert []u8, key []u8) {
    consume g = @lock.lock()
    @cert = cert.clone()
    @key = key.clone()
}

fn PairSource @get() -> ServerConfig {
    consume g = @lock.lock()
    ServerConfig.new(@cert.clone(), @key.clone())
}

fn current_pair(view PairSource) -> fn() forbid Exclusive -> ServerConfig => || view.get()

fn start(consume listener TcpListener, current fn() forbid Exclusive -> ServerConfig,
         stop CancelToken, app Router, policy ServerPolicy) Net Time Detach {
    serve_router_tls_with_config(listener, current, app, policy, stop: Some(stop))
}
```

## Streaming и SSE

```nova
test "serving: SSE — text/event-stream headers + event/data framing" {
    mut r = Router[()].new()
    r.get("/events", fn(req ServerRequest) -> ServerResponse {
        ro chunks [][]u8 = [sse_event("tick", "1"), sse_event("done", "bye")]
        ServerResponse.sse(StreamBody.from_chunks(chunks))
    })!!
    ro wire = serve_once(r, get_req("/events"))
    ro s = wire_str(wire)
    assert(s.contains("content-type: text/event-stream"))
    assert(s.contains("event: tick\ndata: 1\n\n"))
    assert(s.ends_with("0\r\n\r\n"))
}
```

`ServerResponse.stream(status, headers, producer)` строит ответ
`Transfer-Encoding: chunked` для любого тела, чья итоговая длина заранее
не известна; `.sse(producer)` — специализация `text/event-stream`
(проставляет стандартные no-cache заголовки). `StreamBody` — pull-источник
— `stream_body(f)` оборачивает замыкание, возвращающее `Option[[]u8]`
(`None` = конец потока; тело может заблокировать вызывающий fiber,
например цикл `ChanReader.recv()`, что под M:N-рантаймом паркует только
fiber этого соединения, не весь event loop); `StreamBody.from_chunks(list)`
(использовано выше) — удобная форма поверх заранее собранного конечного
списка chunk'ов. `sse_event(event, data)` форматирует одно SSE-событие на
проводе.

Живой сокет-писатель отправляет каждый chunk своим собственным `write_all`
— настоящая инкрементальная доставка, с write-backpressure, идущим
бесплатно из уже существующего поведения `Net.write` (park при полном
буфере) — без специального механизма контроля потока. `serve_once`
(использован в тесте выше, и повсюду в этом наборе доков) вместо этого
полностью **осушает** продюсер в один буфер — итоговые байты на проводе
байт-в-байт идентичны тому, что получает живой клиент, просто
материализованы заранее, а не проталкиваются инкрементально — именно это
и делает функцию пригодной для теста без сокета.

## Фоновые задачи

```nova
test "serving: BackgroundTasks run AFTER the response, in FIFO order" {
    mut order []int = []
    mut bg = BackgroundTasks.new()
    bg.add(|| { order.push(1) })
    bg.add(|| { order.push(2) })
    assert(bg.task_count() == 2)
    bg.drain() // the connection driver calls this once the response bytes are on the wire
    assert(order.len() == 2)
    assert(order[0] == 1)
    assert(order[1] == 2)
}
```

Аналог FastAPI'шного `BackgroundTasks`, собранный целиком на языковых
`spawn`/`supervised` — никакой особой машинерии под капотом: фоновые задачи
ведут себя ровно как обычный конкурентный код Nova. `bg.add(task)`
ставит в очередь `fn() -> ()`, FIFO; `resp.background(bg)` (fluent-сеттер
`mut @background(tasks) -> @` на `ServerResponse`) прикрепляет коллектор к
ответу. Драйвер соединения (`handle_connection`/`serve_connection`)
вызывает `@drain()` **после** того, как байты ответа полностью записаны
клиенту — очередь работы никогда не добавляет латентности обработчику. Задачи
выполняются **по одной**, каждая в своём `supervised`-scope: паникующая
задача изолирована (залогирована через ambient [эффект `Log`](#эффект-log),
по умолчанию stdout), не останавливает задачи, поставленные после неё, и не
роняет процесс.

## Эффект `Log`

```nova
test "serving: Log — info/error lines captured, no stdout scraping" {
    mut lines []str = []
    with Log = capture_log(lines) {
        Log.info("hello")
        Log.error("boom")
    }
    assert(lines.len() == 2)
    assert(lines[0] == "hello")
    assert(lines[1] == "boom")
}
```

`Log` (`src/log.nv`) — ЕДИНСТВЕННАЯ ambient-возможность логирования в этом
пакете — `info` для рядовых строк (строка запроса
[батарейки `log`](batteries.ru.md#log)), `error` для отказов, которые
должен увидеть человек (паника/throw фоновой задачи выше, и паника
обработчика, пойманная recover-500). Она заменила три независимые
ручные копии sink'а (собственные `@emit`/`@sink` у `BackgroundTasks`,
собственные `emit`/`@sink` у батарейки `log`, собственные
`panic_emit`/`@panic_sink` у `ServerPolicy`) — Plan 222.20 §Q3.

Продакшен-код никогда не устанавливает обработчик явно: `real_log()` —
`#default_handler` (D431) — оба уровня идут в stdout, лениво, при первом
ambient-обращении. Тесты перенаправляют через
`with Log = capture_log(lines) { ... }` (`lines` — `Vec[str]`, дополняется
В ПОРЯДКЕ ВЫЗОВОВ — без скрейпинга stdout). Каждая точка вызова в этом
пакете (`BackgroundTasks.@drain()`, `log_apply` батарейки `log`,
recover-500-путь `run_request`) зовёт `Log.info`/`Log.error` как СЫРОЙ
эффект-оп, не через именованную Log-объявляющую функцию —
`--strict-effects` не проверяет сырой оп против эффект-ряда вызывающего,
поэтому ни одна из этих функций не несёт `Log` в своей сигнатуре; там
остаётся только то, что им и так было нужно (`Time`/`Net`/…).

## Связанные документы

**Полный пример:** [`examples/09-graceful`](../examples/09-graceful) — ручки `ServerPolicy` и `BackgroundTasks`, реально запущенные (см. также [`01-hello`](../examples/01-hello) — минимальная форма accept-цикла, и [`07-sse-stream`](../examples/07-sse-stream) — потоки/SSE).

- [handlers-response.md](handlers-response.ru.md) — `ServerResponse`, значение, которое в итоге пишет `serve_router`
- [errors.md](errors.ru.md) — чем пойманная паника отличается по форме от `HttpError`
- [roadmap.md](roadmap.ru.md) — graceful-shutdown с дедлайном для фоновых задач (пока не подключён)
- [`src/net/`](../src/net), [`src/serve/serve.nv`](../src/serve/serve.nv), [`src/background.nv`](../src/background.nv), [`src/background_test.nv`](../src/background_test.nv)
