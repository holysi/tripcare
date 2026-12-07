"""make test-proxy：在真的 Caddy（docker/caddy/Caddyfile）與正式環境的後端 image 上驗證請求大小與逾時限制。

自己起一組用完即丟的容器（資料庫、後端、Caddy），名稱都帶隨機尾碼、只開本機的隨機埠，
不碰開發環境的 compose 服務。需要 docker 與 curl；只用 Python 標準函式庫。
"""

# ruff: noqa: T201  指令列工具，結果直接印出
import http.client
import json
import socket
import ssl
import subprocess
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN = f"tripcare-proxytest-{uuid.uuid4().hex[:8]}"
IMAGE = "tripcare-proxytest-backend"
MIB = 1024 * 1024
# 預期值：入口上限 31 MiB；條款 30 MiB、保單與理賠文件 10 MiB（後端既有的上限）
PROXY_LIMIT = 31 * MIB
CLAUSE_LIMIT = 30 * MIB
DOCUMENT_LIMIT = 10 * MIB
OVERSIZE = PROXY_LIMIT + MIB
# 入口回 413 的本文
TOO_LARGE = {"detail": "上傳的內容超過大小上限，請壓縮或改傳較小的檔案。"}
DB_NAME = "tripcare_proxy_test"
# 測試時把逾時縮短，不用等正式的秒數
TIMEOUT_SECONDS = 20

failures: list[str] = []


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"docker {args[0]} 失敗：{done.stderr.strip()}")
    return done.stdout + done.stderr


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'} {name}" + ("" if ok else f"：{detail}"))
    if not ok:
        failures.append(name)


def start_stack() -> int:
    """回傳 Caddy 的 HTTPS 在本機的埠。"""
    subprocess.run(
        ["docker", "build", "-q", "-f", "backend/Dockerfile", "--target", "prod"]
        + ["-t", IMAGE, "."],
        cwd=ROOT,
        check=True,
    )
    docker("network", "create", RUN)
    docker(
        *["run", "-d", "--name", f"{RUN}-db", "--network", RUN],
        *["--network-alias", "db", "-e", "POSTGRES_PASSWORD=proxytest"],
        *["-e", f"POSTGRES_DB={DB_NAME}"],
        "pgvector/pgvector:pg18",
    )
    wait("資料庫", lambda: docker("exec", f"{RUN}-db", "pg_isready", "-h", "db"))
    docker(
        *["exec", f"{RUN}-db", "psql", "-U", "postgres", "-d", DB_NAME],
        *["-c", "CREATE EXTENSION IF NOT EXISTS vector"],
    )
    env = {
        "ENVIRONMENT": "local",
        "DEV_LOGIN_ENABLED": "true",
        "SESSION_SECRET": "proxytest-session-secret",
        "ADMIN_EMAILS": "admin@example.com",
        # 啟用 LINE webhook，後端才會讀本文
        "LINE_CHANNEL_SECRET": "proxytest",
        "LINE_CHANNEL_ACCESS_TOKEN": "proxytest",
        "LLM_PROVIDER": "fake",
        "POSTGRES_SERVER": "db",
        "POSTGRES_PASSWORD": "proxytest",
        "POSTGRES_DB": DB_NAME,
    }
    docker(
        *["run", "-d", "--name", f"{RUN}-backend", "--network", RUN],
        *["--network-alias", "backend"],
        *[arg for k, v in env.items() for arg in ("-e", f"{k}={v}")],
        IMAGE,
    )
    docker(
        *["run", "-d", "--name", f"{RUN}-caddy", "--network", RUN],
        *["-p", "127.0.0.1::443", "-e", "DOMAIN=localhost"],
        *["-e", f"REQUEST_READ_TIMEOUT={TIMEOUT_SECONDS}s"],
        *["-e", f"REQUEST_HEADER_TIMEOUT={TIMEOUT_SECONDS}s"],
        *["-v", f"{ROOT}/docker/caddy/Caddyfile:/etc/caddy/Caddyfile:ro"],
        "caddy:2-alpine",
    )
    return int(docker("port", f"{RUN}-caddy", "443").split()[0].rsplit(":", 1)[1])


def stop_stack() -> None:
    for name in ("caddy", "backend", "db"):
        subprocess.run(["docker", "rm", "-fv", f"{RUN}-{name}"], capture_output=True)
    subprocess.run(["docker", "network", "rm", RUN], capture_output=True)


def wait(name: str, probe, seconds: int = 90) -> None:
    for _ in range(seconds):
        try:
            probe()
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError(f"{name} 等了 {seconds} 秒還沒就緒")


class Client:
    def __init__(self, port: int) -> None:
        self.port = port
        self.cookie = ""
        self.tls = ssl._create_unverified_context()  # Caddy 內建 CA 的憑證

    def connect(self) -> http.client.HTTPSConnection:
        return http.client.HTTPSConnection(
            "localhost", self.port, context=self.tls, timeout=60
        )

    def request(
        self,
        method: str,
        path: str,
        body: bytes | list[bytes] | None = None,
        content_type: str = "application/json",
    ) -> tuple[int, bytes]:
        """body 給 list 時用 chunked 傳送（沒有 Content-Length）。"""
        conn = self.connect()
        headers = {"Content-Type": content_type, "Cookie": self.cookie}
        try:
            try:
                conn.request(
                    method,
                    path,
                    body=iter(body) if isinstance(body, list) else body,
                    headers=headers,
                    encode_chunked=isinstance(body, list),
                )
            except BrokenPipeError, ConnectionResetError, ssl.SSLError:
                pass  # 伺服器拒收後面的本文；回應仍可能讀得到
            response = conn.getresponse()
            if cookie := response.getheader("Set-Cookie"):
                self.cookie = cookie.split(";")[0]
            return response.status, response.read()
        finally:
            conn.close()

    def declare(self, path: str, length: int) -> tuple[int, bytes]:
        """只送標頭與開頭幾個位元組：回應來了就表示不必收完本文就拒絕。"""
        conn = self.connect()
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(length))
            conn.endheaders(b"{")
            conn.sock.settimeout(10)
            response = conn.getresponse()
            return response.status, response.read()
        except TimeoutError:
            return 0, b""
        finally:
            conn.close()


def padded_pdf(size: int) -> bytes:
    """剛好 size 位元組、沒有文字的單頁 PDF（後端解析得開）；太小時只給檔頭。"""
    if size < 1024:
        return b"%PDF-1.4\n".ljust(size, b"0")

    def build(padding: int) -> bytes:
        objects = [
            b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 100 100]>>",
            b"<</Length %d>>stream\n%s\nendstream" % (padding, b"0" * padding),
        ]
        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for number, obj in enumerate(objects, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
        xref = len(out)
        out += b"xref\n0 5\n0000000000 65535 f \n"
        out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
        out += b"trailer\n<</Size 5/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref
        return bytes(out)

    padding = size - 1024
    for _ in range(3):  # 長度欄位的位數會影響總長，調到剛好
        padding += size - len(build(padding))
    pdf = build(padding)
    assert len(pdf) == size
    return pdf


def multipart(size: int, fields: dict[str, str] | None = None) -> tuple[bytes, str]:
    """檔案剛好 size 位元組的 multipart 本文，與它的 Content-Type。"""
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in (fields or {}).items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="a.pdf"\r\nContent-Type: application/pdf\r\n\r\n'.encode()
    )
    parts.append(padded_pdf(size))
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def chunks(data: bytes) -> list[bytes]:
    return [data[i : i + MIB] for i in range(0, len(data), MIB)]


def rejected_by_proxy(status: int, reply: bytes) -> bool:
    try:
        return status == 413 and json.loads(reply) == TOO_LARGE
    except ValueError:
        return False


def backend_saw(marker: str) -> bool:
    time.sleep(1)  # 等 access log 寫出
    return marker in docker("logs", f"{RUN}-backend")


def login(port: int, email: str) -> Client:
    client = Client(port)
    status, body = client.request(
        "POST", "/api/v1/auth/dev-login", json.dumps({"email": email}).encode()
    )
    if status != 200:
        raise RuntimeError(f"測試登入失敗：{status} {body[:200]!r}")
    return client


def create_incident(user: Client) -> tuple[str, str]:
    """用方案資料建一張保單與一個事件，回傳兩個 id。"""
    docker("exec", f"{RUN}-backend", "python", "-m", "app.seed", "load")
    sql = "SELECT plan_code, sum_insured FROM plan_premium ORDER BY plan_code, sum_insured"
    rows = docker(
        "exec",
        f"{RUN}-db",
        "psql",
        "-U",
        "postgres",
        "-d",
        DB_NAME,
        "-tAF",
        " ",
        "-c",
        sql,
    ).splitlines()
    for row in rows:
        plan_id, amount = row.split()
        status, body = user.request(
            "POST",
            "/api/v1/policies/manual",
            json.dumps({"plan_id": plan_id, "sum_insured": int(amount)}).encode(),
        )
        if status == 201:
            break
    else:
        raise RuntimeError("建不出測試保單")
    policy_id = json.loads(body)["id"]
    status, body = user.request(
        "POST",
        f"/api/v1/policies/{policy_id}/incidents",
        json.dumps({"description": "行李遺失", "destination": "日本"}).encode(),
    )
    if status != 201:
        raise RuntimeError(f"建不出測試事件：{status} {body[:200]!r}")
    return policy_id, json.loads(body)["incident"]["incident_id"]


def check_uploads(port: int) -> None:
    user = login(port, "user@example.com")
    admin = login(port, "admin@example.com")
    policy_id, incident_id = create_incident(user)

    clause = {"insurance_code": "PROXY01", "insurance_name": "代理測試險"}
    uploads = [
        ("保單", user, "/api/v1/policies", DOCUMENT_LIMIT, None, {422}),
        (
            "行程理賠文件",
            user,
            f"/api/v1/policies/{policy_id}/documents",
            DOCUMENT_LIMIT,
            None,
            {201},
        ),
        (
            "事件理賠文件",
            user,
            f"/api/v1/incidents/{incident_id}/documents",
            DOCUMENT_LIMIT,
            None,
            {201},
        ),
        ("合訂本", admin, "/api/v1/ingest/bundles", CLAUSE_LIMIT, None, {201, 422}),
        # 單一險種放最後：收下後會在背景處理
        ("單一險種條款", admin, "/api/v1/ingest/jobs", CLAUSE_LIMIT, clause, {202}),
    ]
    for name, client, path, limit, fields, accepted in uploads:
        body, content_type = multipart(limit + 1, fields)
        status, reply = client.request("POST", path, body, content_type)
        check(
            f"{name}：超過後端上限 1 位元組時由後端回 413",
            status == 413 and "檔案超過".encode() in reply,
            (status, reply[:200]),
        )
        body, content_type = multipart(limit, fields)
        status, reply = client.request("POST", path, body, content_type)
        check(
            f"{name}：剛好上限的檔案通過入口", status in accepted, (status, reply[:200])
        )

    body, content_type = multipart(DOCUMENT_LIMIT)
    status, reply = user.request("POST", "/api/v1/policies", chunks(body), content_type)
    check(
        "串流（沒有 Content-Length）的正常上傳不受阻",
        status == 422,
        (status, reply[:200]),
    )

    body, content_type = multipart(CLAUSE_LIMIT, clause)
    status, _ = user.request("POST", "/api/v1/ingest/jobs", body, content_type)
    check("非管理者上傳條款仍是 403", status == 403, status)
    body, content_type = multipart(100)
    status, _ = Client(port).request("POST", "/api/v1/policies", body, content_type)
    check("未登入上傳保單仍是 401", status == 401, status)


def check_oversize(port: int) -> None:
    user = login(port, "user@example.com")
    paths = ["/api/v1/policies", "/mcp", "/line/webhook", "/flower/x", "/spa-route"]
    for path in paths:
        marker = f"declared-{uuid.uuid4().hex}"
        status, reply = user.declare(f"{path}?{marker}", OVERSIZE)
        check(
            f"{path}：宣告超大 Content-Length 立即回 413 與說明",
            rejected_by_proxy(status, reply),
            (status, reply[:200]),
        )
        check(f"{path}：超大請求沒有轉給後端", not backend_saw(marker))

    body, content_type = multipart(OVERSIZE)
    status, reply = user.request("POST", "/api/v1/policies", chunks(body), content_type)
    check(
        "超大的 chunked 上傳回 413 與說明",
        rejected_by_proxy(status, reply),
        (status, reply[:200]),
    )
    status, reply = user.request(
        "POST", "/api/v1/auth/dev-login", chunks(b"0" * OVERSIZE)
    )
    check(
        "/api/v1/auth/dev-login：超大的 chunked 本文回 413 與說明",
        rejected_by_proxy(status, reply),
        (status, reply[:200]),
    )
    # LINE webhook 後端自己的上限（1 MiB）比入口小，串流時由後端先回 413
    status, reply = user.request("POST", "/line/webhook", chunks(b"0" * OVERSIZE))
    check(
        "/line/webhook：超大的 chunked 本文回 413",
        status == 413,
        (status, reply[:200]),
    )

    # /mcp 沒有存取權杖時後端不讀本文就拒絕
    status, reply = user.request("POST", "/mcp", chunks(b"0" * OVERSIZE))
    check(
        "/mcp：超大的 chunked 本文被拒絕", status in (401, 413), (status, reply[:200])
    )

    # HTTP/2 沒有 chunked，改用不帶長度的串流（瀏覽器實際走的協定）
    done = subprocess.run(
        ["curl", "-sk", "--http2", "-X", "POST", "-T", "-"]
        + [
            "-w",
            "\n%{http_code} %{http_version}",
            "-H",
            "Content-Type: application/json",
        ]
        + [f"https://localhost:{port}/api/v1/auth/dev-login"],
        input=b"0" * OVERSIZE,
        capture_output=True,
        timeout=60,
    )
    reply, _, status_line = done.stdout.rpartition(b"\n")
    check(
        "HTTP/2 超大串流回 413 與說明",
        status_line == b"413 2" and rejected_by_proxy(413, reply),
        done.stdout[:200],
    )


def stalls(port: int, request: bytes) -> bool:
    """送出不完整的請求後不再傳：伺服器要在逾時後結束它，而不是一直等。"""
    context = ssl._create_unverified_context()
    with socket.create_connection(("localhost", port)) as raw:
        with context.wrap_socket(raw, server_hostname="localhost") as conn:
            conn.settimeout(TIMEOUT_SECONDS * 2)
            conn.sendall(request)
            started = time.monotonic()
            try:
                while conn.recv(4096):
                    pass
            except TimeoutError:
                return False
            except OSError:
                pass
    return time.monotonic() - started < TIMEOUT_SECONDS * 2


def check_timeouts(port: int) -> None:
    check(
        "標頭傳不完會逾時",
        stalls(port, b"GET /api/v1/health HTTP/1.1\r\nHost: localhost\r\n"),
    )
    check(
        "本文傳不完會逾時",
        stalls(
            port,
            b"POST /api/v1/auth/dev-login HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Type: application/json\r\nContent-Length: 100\r\n"
            b"Connection: close\r\n\r\n{",
        ),
    )


def main() -> None:
    try:
        port = start_stack()

        def healthy() -> None:
            status, _ = Client(port).request("GET", "/api/v1/health")
            assert status == 200

        wait("後端", healthy)
        check_uploads(port)
        check_oversize(port)
        check_timeouts(port)
        status, body = Client(port).request("GET", "/api/v1/health")
        check("最後健康檢查正常", status == 200, (status, body[:200]))
    finally:
        stop_stack()
    if failures:
        raise SystemExit(f"{len(failures)} 項失敗")
    print("全部通過")


if __name__ == "__main__":
    main()
