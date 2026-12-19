# pymaillib

An IMAP client library for Python 3.9+.

* a blocking client built on `imaplib` and an `asyncio` client, with the same API
* messages that load their parts on demand, like JavaMail or asyncpg (`await client.load(msg.text)`)
* flags, delete, copy, move, SORT, THREAD, CONDSTORE, special-use folders, paging, streaming of large attachments
* TLS certificates are verified by default
* an IMAP response tokenizer in Cython (about 4× faster), with an identical pure Python fallback
* a mock IMAP server (`pymaillib.testing`) to test your own code without a real server

```
pip install pymaillib
```

Wheels contain the compiled tokenizer. Without it (no compiler, PyPy) the pure Python one is used;
`pymaillib.imap.parsers.COMPILED` tells which. Set `PYMAILLIB_PURE_PYTHON=1` to force the Python one.

## Quick start

```python
from pymaillib.imap.client import ImapClient
from pymaillib.user import UserCredentials

settings = {'host': 'imap.example.com', 'port': 993, 'secure': True}

with ImapClient(settings, UserCredentials('me@example.com', 'secret')) as client:
    inbox = client.folder_by_name('INBOX')
    for message in client.messages(inbox, uids='1:*'):
        print(message.uid, message.subject, message.from_[0].addr_spec, message.seen)
```

`client.messages()` is one FETCH with the cheap data only: UID, flags, envelope (subject, from, to, date …),
size and internal date. Nothing else is downloaded until you ask.

### Lazy loading

```python
with ImapClient(settings, credentials) as client:
    messages = client.messages(inbox, uids='1:20')

    messages[0].text            # <not loaded ...>; using it as a value raises NotLoadedError

    text = client.load(messages[0].text)                  # one value
    text, html = client.load(messages[1].text, messages[1].html)
    client.load(messages[2], 'headers', 'attachments')    # several attributes of an entity

    # all messages at once: one FETCH per folder, BODY.PEEK, so nothing is marked as read
    client.load(*[m.text for m in messages[3:]])   # (attributes that are loaded already are refused)
```

| attribute     | value                                              |
|---------------|----------------------------------------------------|
| `headers`     | `EmailMessage` with every header                   |
| `structure`   | `BodyStructure`                                    |
| `text`, `html`| decoded `str`, or `None` if there is no such part  |
| `attachments` | list of `Attachment` (`filename`, `size`, lazy `content`) |
| `raw`         | the complete `EmailMessage`                        |

Dependencies are resolved for you: `text` needs `structure`, so `load(msg.text)` fetches the structure first and
the part afterwards. The request plan is built without I/O (`pymaillib.imap.entity.lazy.plan_load`) and is
driven by the blocking and the asyncio client alike.

### Changing messages

```python
client.add_flags(message, '\\Seen', '\\Flagged')    # message.flags is updated
client.remove_flags(messages, '\\Flagged')
client.copy(messages, 'Archive')                    # {old uid: new uid}
client.move(messages, client.special_folder('\\Trash'))   # uses MOVE, else COPY + delete
client.delete(messages)                             # \Deleted + EXPUNGE of just these UIDs (UIDPLUS)
```

Messages remember the `UIDVALIDITY` of the folder when they were listed. If the folder was rebuilt meanwhile,
every operation on them raises `ImapUidValidityChanged` instead of touching the wrong message: list the folder again.
After `move()` the message object points to its new folder and UID.

### Searching, sorting, threads, paging

```python
from pymaillib.imap.query.builders.search import SearchQueryBuilder

client.select_folder(inbox)
uids = list(client.search(SearchQueryBuilder().unseen(), uid=True))
client.sort(['REVERSE', 'DATE'])                   # UIDs
client.sorted_messages(inbox, ['SUBJECT'])         # ImapMessage objects
client.threads(inbox)                              # [[msg, msg, [msg]], [msg]]

for message in client.iter_messages(inbox, page_size=500, reverse=True):
    ...                                            # a 200k message folder is never one FETCH
```

### Large attachments

```python
client.load(message, 'attachments')
with open('big.zip', 'wb') as out:
    for chunk in client.stream(message.attachments[0], chunk_size=1 << 20):
        out.write(chunk)                           # partial BODY.PEEK[n]<offset.size>, decoded on the fly
```

### Sync with CONDSTORE

```python
messages, mark = client.changes(inbox, since_modseq=0)   # store `mark`
...
changed, mark = client.changes(inbox, since_modseq=mark) # only what changed or arrived since
```

### asyncio

```python
import asyncio
from pymaillib.imap.aio import AsyncImapClient

async def main():
    client = await AsyncImapClient.connect('imap.example.com', 993, ssl=True)
    async with client:
        await client.login('me@example.com', 'secret')
        inbox = next(f for f in await client.folders() if f.name == 'INBOX')
        messages = await client.messages(inbox)
        text = await client.load(messages[0].text)
        async for message in client.iter_messages(inbox, page_size=200):
            ...
        async for line in client.idle(timeout=600):  # b'4 EXISTS'
            break

asyncio.run(main())
```

Every method of the blocking client above exists with `await` (and `async for` for the generators) in the
asyncio client. Commands are serialized on one connection; use one client per concurrent task.

### Waiting for mail (IDLE)

```python
client.select_folder(inbox)
for event in client.idle(timeout=600):      # b'4 EXISTS', b'2 EXPUNGE', b'1 FETCH (FLAGS (\\Seen))'
    if event.endswith(b'EXISTS'):
        break                               # DONE is sent, the client is usable again
```

IDLE is ended and started again every 25 minutes (servers drop clients after 30), the loop does not notice.
The connection is busy meanwhile: use a second client for other work.

### Connection pool

```python
from pymaillib.imap.pool import AsyncImapPool

pool = AsyncImapPool.create('imap.example.com', 993, 'me', 'secret', ssl=True, size=4)
async with pool.acquire() as client:        # waits if all 4 are in use
    await client.messages(inbox)
await pool.close()
```

Broken or cancelled connections are discarded, a server answer of NO/BAD keeps the connection.

## Logging in

| credentials                       | what is used                                            |
|-----------------------------------|---------------------------------------------------------|
| `UserCredentials(user, password)` | `LOGIN`; `auth = PLAIN` uses AUTHENTICATE PLAIN          |
| `OAuth2Credentials(user, token)`  | `XOAUTH2`; `auth = OAUTHBEARER` for the standard one     |

`token` may be a function: it is called at every login, so a reconnect gets a fresh token.

```python
from pymaillib.user import OAuth2Credentials

credentials = OAuth2Credentials('me@example.com', lambda: refresh_access_token())
client = ImapClient({'host': 'imap.example.com', 'secure': True}, credentials)
client = await AsyncImapClient.open('imap.example.com', 993, credentials, ssl=True)
```

`starttls = yes` upgrades a plain connection (port 143) before anything is sent. If the server does not offer
STARTTLS, or the certificate is not trusted, the connection is closed: nothing falls back to plain text. `LOGIN` is
never sent while the server advertises `LOGINDISABLED`.

## Lost connections

When the connection drops, the clients connect again, log in, select the folder again and repeat the command, but
only if the command changes nothing (FETCH, SEARCH, SORT, LIST, SELECT ...). A STORE, COPY, MOVE or EXPUNGE raises
(`ImapConnectionLost`, `ImapClientAbort`) because it may have been done; the next command uses a new connection.
Messages you hold remember the UIDVALIDITY of their folder: if it changed meanwhile loading them raises
`ImapUidValidityChanged` instead of returning another message. `reconnect` (default 1) and `reconnect_delay`
(seconds, doubled for every attempt) control it; `reconnect = 0` switches it off.

## Sending mail

```python
from email.message import EmailMessage
from pymaillib.smtp import SmtpClient, AsyncSmtpClient

message = EmailMessage()
message['From'], message['To'], message['Subject'] = 'me@example.com', 'you@example.com', 'hi'
message['Bcc'] = 'hidden@example.com'           # receives the mail, is removed from the header
message.set_content('hello')

with SmtpClient({'host': 'smtp.example.com', 'secure': True, 'secure_type': 'STARTTLS'}, credentials) as smtp:
    smtp.send(message)

smtp = await AsyncSmtpClient.open('smtp.example.com', 465, credentials, ssl=True)
async with smtp:
    await smtp.send(message)
```

`secure_type` is `SSL` (port 465) or `STARTTLS` (587); without `secure` the connection is plain. STARTTLS is never
skipped silently. Refused recipients raise
`SmtpRecipientsRefused` which lists who was refused and who got the mail. `UserMailbox.smtp()` returns a client for
the account.

## TLS

`secure = True` uses TLS from the first byte (port 993). The certificate chain and host name are verified
against the system CAs.

| setting            | meaning                                                          |
|--------------------|------------------------------------------------------------------|
| `cafile`, `capath` | trust only these CAs (private CA, self signed certificate)       |
| `certfile`, `keyfile` | client certificate                                            |
| `verify`           | `no` switches verification off (insecure, for tests only)        |
| `ssl_context`      | your own `ssl.SSLContext`                                        |
| `max_literal_size` | the connection is dropped if the server announces a bigger message (default 256 MiB) |

See `pymail.ini` for the configuration file format (`pymaillib.settings.Config`).

## Testing your code

```python
from pymaillib.testing import MockImapServer

with MockImapServer() as server:               # real sockets on 127.0.0.1
    server.add_message('INBOX', b'Subject: hi\n\nbody\n')
    settings = {'host': server.host, 'port': server.port}
    ...                                        # user 'user', password 'secret'
```

It implements LIST/LSUB, SELECT/EXAMINE, FETCH (BODYSTRUCTURE, partial BODY, …), STORE, SEARCH, SORT, THREAD,
COPY/MOVE, APPEND, EXPUNGE, IDLE, NAMESPACE, ID, CONDSTORE, UIDPLUS, SPECIAL-USE, STARTTLS, AUTHENTICATE
(PLAIN, XOAUTH2, OAUTHBEARER) and optional TLS. `MockSmtpServer` does the same for SMTP (`server.messages` holds
what was sent).
`server.hooks['COMMAND']` injects faults, `server.capabilities` switches extensions off, `server.push()` sends
untagged responses to idling clients. `python -m pymaillib.testing --stdio` serves one session on stdin/stdout.

## Development

```
python -m venv .venv && .venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest                       # compiled parser
PYMAILLIB_PURE_PYTHON=1 .venv/bin/python -m pytest
make ext                                         # rebuild the Cython tokenizer in place
```

## License

WTFPL
