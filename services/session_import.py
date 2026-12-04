"""Импорт авторизованных сессий Telethon и Pyrogram."""
import asyncio, json, os, shutil, sqlite3, tempfile
from pathlib import Path
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import AuthKeyUnregisteredError, ApiIdInvalidError
from pyrogram import Client as PyrogramClient
from services.crypto import encrypt
from db import now

class SessionImportError(RuntimeError): pass


def load_json_file(path, limit):
    """Общий разбор JSON для всех форматов импорта: проверка размера + читаемости."""
    path = Path(path)
    if path.stat().st_size > limit:
        raise SessionImportError("JSON-файл превышает допустимый размер.")
    try:
        return json.loads(path.read_text("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SessionImportError("Не удалось прочитать JSON.") from exc


def detect_session_kind(path):
    """Определяет тип файла .session по его таблицам: Telethon или Pyrogram."""
    try:
        conn = sqlite3.connect(str(path))
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
        conn.close()
    except sqlite3.Error as exc:
        raise SessionImportError("Файл не является корректной SQLite-сессией.") from exc
    if {"server_address", "port"}.issubset(cols):
        return "telethon"
    if {"api_id", "test_mode", "user_id"}.issubset(cols):
        return "pyrogram"
    return None


class SessionImporter:
    def __init__(self, db, pool, added_by):
        self.db, self.pool, self.added_by = db, pool, added_by

    async def _save(self, session_string, api_id, api_hash, me, phone=None, client_type="telethon", label=None, action="import_session"):
        if not me or not getattr(me, "id", None):
            raise SessionImportError("Telegram не вернул данные пользователя аккаунта.")
        # Старый клиент отключается до замены шифротекста.
        old = await self.db.one("SELECT id FROM accounts WHERE tg_user_id=?", (int(me.id),))
        if old:
            await self.pool.disconnect(old["id"])
        username = getattr(me, "username", None)
        await self.db.run(
            """INSERT INTO accounts(label,api_id,api_hash,session_enc,phone,tg_user_id,tg_username,
                   status,added_by,client_type,created_at) VALUES(?,?,?,?,?,?,?,'free',?,?,?)
               ON CONFLICT(tg_user_id) WHERE tg_user_id IS NOT NULL DO UPDATE SET
                   label=excluded.label,api_id=excluded.api_id,api_hash=excluded.api_hash,
                   session_enc=excluded.session_enc,phone=excluded.phone,tg_username=excluded.tg_username,
                   status='free',leased_by=NULL,lease_token=NULL,leased_at=NULL,lease_until=NULL,
                   session_lost=0,check_failures=0,
                   added_by=excluded.added_by,client_type=excluded.client_type""",
            (label or f"Аккаунт {me.id}", int(api_id), api_hash, encrypt(session_string), phone,
             int(me.id), username, self.added_by, client_type, now()))
        # Invalidate again after persisting the new session. The monitor can
        # reconnect in the gap between the first disconnect and this UPSERT;
        # without this second eviction, ClientPool may keep that stale client
        # indefinitely because it only checks is_connected().
        row = await self.db.one("SELECT id FROM accounts WHERE tg_user_id=?", (int(me.id),))
        await self.pool.disconnect(row["id"])
        await self.db.run(
            "INSERT INTO account_events(account_id,user_id,action,detail,created_at) VALUES(?,?,?,?,?)",
            (row["id"], self.added_by, action, f"Импортирован {client_type}; tg_user_id={me.id}", now()))
        return row["id"]

    async def import_session_file(self, path, label=None):
        path = Path(path)
        if path.stat().st_size > 5 * 1024 * 1024:
            raise SessionImportError("Файл .session превышает 5 МБ.")
        kind = detect_session_kind(path)
        if kind == "telethon":
            return await self._import_telethon_file(path, label)
        if kind == "pyrogram":
            return await self._import_pyrogram_file(path, label)
        raise SessionImportError("Неизвестный формат .session. Ожидался файл Telethon или Pyrogram.")

    async def import_pair(self, session_path, json_path, label=None):
        """Пара файлов .session + .json (формат «session_file/app_id/app_hash/phone/twoFA»):
        api_id/api_hash берутся из json, а не из общих переменных окружения бота, иначе
        Telegram отклоняет сессию, выданную под другое приложение. Пароль 2FA из json
        сохраняется в карточку аккаунта, если он указан."""
        session_path = Path(session_path)
        if session_path.stat().st_size > 5 * 1024 * 1024:
            raise SessionImportError("Файл .session превышает 5 МБ.")
        data = load_json_file(json_path, 1024 * 1024)
        api_id = data.get("app_id") or data.get("api_id")
        api_hash = data.get("app_hash") or data.get("api_hash")
        phone = data.get("phone") or data.get("phone_number")
        twofa = data.get("twoFA") or data.get("twofa") or data.get("password")
        if isinstance(twofa, str):
            twofa = twofa.strip() or None
        else:
            twofa = None
        kind = detect_session_kind(session_path)
        if kind == "telethon":
            acc_id = await self._import_telethon_file(session_path, label, api_id=api_id, api_hash=api_hash, phone_hint=phone)
        elif kind == "pyrogram":
            acc_id = await self._import_pyrogram_file(session_path, label, api_id=api_id, api_hash=api_hash, phone_hint=phone)
        else:
            raise SessionImportError("Неизвестный формат .session. Ожидался файл Telethon или Pyrogram.")
        if twofa:
            await self.db.run("UPDATE accounts SET twofa_enc=? WHERE id=?", (encrypt(twofa), acc_id))
        return acc_id, bool(twofa)

    async def _disconnect_safely(self, client):
        """Отключает временный клиент, не маскируя исходную ошибку импорта."""
        try:
            if client and client.is_connected():
                await asyncio.wait_for(client.disconnect(), 15)
        except Exception:
            # При сетевом тайм-ауте disconnect тоже может завершиться ошибкой.
            # Рабочая копия сессии всё равно будет удалена вместе с временной папкой.
            pass

    async def _import_telethon_file(self, path, label, api_id=None, api_hash=None, phone_hint=None):
        api_id = int(api_id or os.getenv("API_ID") or 0)
        api_hash = api_hash or os.getenv("API_HASH", "")
        if not api_id or not api_hash:
            raise SessionImportError(
                "Не удалось определить API_ID/API_HASH: задайте их в .env бота, либо приложите "
                ".json с полями app_id/app_hash для этого аккаунта.")

        # Telegram/Telethon записывает update_state и другие данные в SQLite.
        # Не открываем присланный файл напрямую: на хостингах он может быть read-only.
        # Работаем с отдельной копией, оригинал пользователя остаётся нетронутым.
        with tempfile.TemporaryDirectory(prefix="warden-telethon-import-") as workdir:
            working_path = Path(workdir) / path.name
            shutil.copy2(path, working_path)
            os.chmod(working_path, 0o600)
            client = TelegramClient(str(working_path), api_id, api_hash)
            try:
                await asyncio.wait_for(client.connect(), 60)
                me = await asyncio.wait_for(client.get_me(), 30)
                if not me:
                    raise SessionImportError("Сессия не авторизована или отозвана.")
                session = StringSession.save(client.session)
                return await self._save(session, api_id, api_hash, me,
                                        getattr(me, "phone", None) or phone_hint, "telethon", label)
            except AuthKeyUnregisteredError as exc:
                raise SessionImportError("Авторизация отозвана: AuthKeyUnregistered.") from exc
            except ApiIdInvalidError as exc:
                raise SessionImportError("API_ID/API_HASH не подходят для этой сессии.") from exc
            except asyncio.TimeoutError as exc:
                raise SessionImportError(
                    "Telegram не ответил за 60 секунд. Проверьте исходящее подключение сервера к Telegram и повторите импорт."
                ) from exc
            finally:
                await self._disconnect_safely(client)

    async def _import_pyrogram_file(self, path, label, api_id=None, api_hash=None, phone_hint=None):
        api_hash = api_hash or os.getenv("API_HASH", "")
        if not api_hash:
            raise SessionImportError(
                "Не удалось определить API_HASH: задайте его в .env бота, либо приложите "
                ".json с полем app_hash для этого аккаунта.")

        # Pyrogram также изменяет SQLite-файл при подключении и отключении.
        # Копируем его во временную доступную для записи директорию.
        with tempfile.TemporaryDirectory(prefix="warden-pyrogram-import-") as workdir:
            working_path = Path(workdir) / path.name
            shutil.copy2(path, working_path)
            os.chmod(working_path, 0o600)
            kwargs = dict(name=working_path.stem, workdir=workdir, api_hash=api_hash,
                          in_memory=False, no_updates=True)
            if api_id:
                kwargs["api_id"] = int(api_id)
            client = PyrogramClient(**kwargs)
            try:
                await asyncio.wait_for(client.connect(), 60)
                me = await asyncio.wait_for(client.get_me(), 30)
                if not me:
                    raise SessionImportError("Сессия Pyrogram не авторизована.")
                session = await client.export_session_string()
                resolved_api_id = int(api_id) if api_id else (client.api_id or await client.storage.api_id())
                return await self._save(session, resolved_api_id, api_hash, me,
                                        getattr(me, "phone_number", None) or phone_hint, "pyrogram", label)
            except asyncio.TimeoutError as exc:
                raise SessionImportError(
                    "Telegram не ответил за 60 секунд. Проверьте исходящее подключение сервера к Telegram и повторите импорт."
                ) from exc
            finally:
                await self._disconnect_safely(client)

    async def import_json(self, path, label=None):
        data = load_json_file(path, 1024 * 1024)
        api_id = int(data.get("api_id") or os.getenv("API_ID") or 0)
        api_hash = data.get("api_hash") or os.getenv("API_HASH", "")
        session = data.get("session_string")
        if session:
            if not api_id or not api_hash:
                raise SessionImportError("Для JSON задайте api_id/api_hash или API_ID/API_HASH в .env.")
            return await self._verify_string(session, api_id, api_hash, label, "import_json")
        if all(k in data for k in ("auth_key", "dc_id", "user_id")):
            if not api_id or not api_hash:
                raise SessionImportError("Для дампа auth_key задайте API_ID и API_HASH в .env.")
            try:
                auth_key = data["auth_key"]
                if isinstance(auth_key, str):
                    import base64
                    auth_key = base64.b64decode(auth_key)
                from telethon.crypto import AuthKey
                from telethon.sessions import MemorySession
                mem = MemorySession()
                mem.set_dc(int(data["dc_id"]), data.get("server_address", "149.154.167.51"), int(data.get("port", 443)))
                mem.auth_key = AuthKey(data=auth_key)
                session = StringSession.save(mem)
            except Exception as exc:
                raise SessionImportError("Поля auth_key/dc_id не удалось преобразовать в Telethon StringSession.") from exc
            return await self._verify_string(session, api_id, api_hash, label, "import_json")
        raise SessionImportError(
            "Этот JSON не содержит session_string и не является дампом auth_key/dc_id/user_id. "
            "Если это метаданные к файлу .session (app_id/app_hash/phone/twoFA) — пришлите вместе с ними сам файл .session.")

    async def _verify_string(self, session, api_id, api_hash, label, action):
        client = TelegramClient(StringSession(session), api_id, api_hash)
        try:
            await asyncio.wait_for(client.connect(), 60)
            me = await asyncio.wait_for(client.get_me(), 30)
            if not me:
                raise SessionImportError("Сессия не авторизована или отозвана.")
            return await self._save(StringSession.save(client.session), api_id, api_hash, me,
                                    getattr(me, "phone", None), "telethon", label, action)
        except AuthKeyUnregisteredError as exc:
            raise SessionImportError("Сессия отозвана Telegram.") from exc
        except ApiIdInvalidError as exc:
            raise SessionImportError("Неверные API_ID/API_HASH.") from exc
        except asyncio.TimeoutError as exc:
            raise SessionImportError(
                "Telegram не ответил за 60 секунд. Проверьте исходящее подключение сервера к Telegram."
            ) from exc
        finally:
            await self._disconnect_safely(client)
