---
status: accepted
---

# 登入 session 存在伺服器端，登出即撤銷

取代 [ADR-0008](0008-google-oauth-cookie-session.md) 的「簽章 cookie 沒有伺服器端的 session 表」取捨（[ADR-0020](0020-google-login-and-incremental-authorization.md) 沿用的部分一併更新）。原本的 cookie 只有簽章過的使用者 ID，登出只清掉瀏覽器上的那份，被複製走的 cookie 仍可使用，要作廢只能換 `SESSION_SECRET` 讓所有人登出。保單與理賠資料是個人資料，我們決定每次登入在資料庫建一筆 session（`user_session`）。

- cookie 仍由 Starlette `SessionMiddleware` 簽章，維持 HttpOnly、SameSite=Lax，正式環境加 Secure；登入狀態只放一個 32 bytes 的隨機憑證。資料庫只存它的 SHA-256（高熵隨機值不需要慢雜湊），明文不寫進資料庫與 log。
- 每個受保護請求查資料庫：憑證存在、未過期、使用者還在，才算登入。Google 授權的 callback 也用同一個判斷。
- 一次登入最長 14 天，從登入起算，使用中不延長。
- 登出只刪除目前這一筆，可重複呼叫；其他裝置、Google 授權、存取權杖（[ADR-0032](0032-mcp-server-with-access-tokens-read-only.md)）不受影響。同一個瀏覽器重新登入時，原本那一筆一併刪除。
- 過期的資料列在任何人登入時刪除，不另設排程。

## Considered Options

- **session 表**（採用）：每個請求多一次查詢，但本來就要查使用者，改成一次 join。
- **在使用者上記版本號寫進 cookie**：登出只能讓所有裝置一起失效。
- **Redis 存 session**：Redis 目前只當佇列（[ADR-0031](0031-reminder-email-with-celery-redis.md)），不想讓登入依賴它。

## Consequences

- 部署後，原本只有使用者 ID 的舊 cookie 一律無效，**所有既有使用者要重新登入一次**。
- 退版到舊程式時，新格式的 cookie 在舊版也無效，使用者同樣要重新登入。
