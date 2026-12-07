"""HTTP-klient mot Vigilos foreldre-API.

Endepunktene under `# Kjente endepunkter` er verifisert via
https://github.com/brujoand/vigilo2smtp. Nye endepunkter (ukesplan, nyheter,
fravær) legges til her etter hvert som de kartlegges — bruk `get()` /
MCP-verktøyet `api_get` til å utforske.
"""

import base64
import binascii
import io
import hashlib
import html
import json
import math
import threading
import time
from contextlib import contextmanager
import re
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx

from .read_cache import ReadCache
from .auth import AuthError, AuthLockTimeout, TokenStore, auth_budget, user_id_from_jwt
from .http_logging import LoggedClient, logged_get
from .config import API_BASE, APP_VERSION, WEB_API_BASE
from .transport import JSON_CONTENT_TYPE, android_client, android_json, is_filestorage


class WriteOutcomeUnknown(RuntimeError):
    """Skrivekallet kan ha blitt behandlet; ikke send det på nytt automatisk."""


class SearchIncomplete(RuntimeError):
    """Forventet ufullstendig søk; trygt å vise uten serverinnhold."""


def _absence_dates(from_date: str, to_date: str) -> tuple[str, str]:
    """ISO-dager inkludert begge ender til appens eksklusive datoperiode."""
    if not all(isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)
               for d in (from_date, to_date)):
        raise ValueError("Datoene må ha format YYYY-MM-DD.")
    start, end = date.fromisoformat(from_date), date.fromisoformat(to_date)
    if end < start:
        raise ValueError("to_date kan ikke være før from_date.")
    if end == date.max:
        raise ValueError("to_date må tillate sluttdato dagen etter.")
    return start.strftime("%d.%m.%Y"), (end + timedelta(days=1)).strftime("%d.%m.%Y")


def iso_week(d: date | None = None) -> str:
    """ISO-uke på formatet Vigilo bruker, f.eks. "2026-38"."""
    y, w, _ = (d or date.today()).isocalendar()
    return f"{y}-{w:02d}"


# Appen (FileUtils.getMimeType): filending -> AttachmentMimeTypeApiModel, sendt som
# enum-namn (Gson utan adapter). Rekkjefølgja og "inneheld"-testen er appens, så
# t.d. .pptx blir POWERPOINT. UNDEFINED blir avvist, som i appen.
ATTACHMENT_TYPES = (
    (("jpg", "jpeg"), "IMAGE_JPEG"), (("png",), "PNG"), (("pdf",), "APP_PDF"),
    (("gif",), "GIF"), (("rtf",), "RTF"), (("csv",), "CSV"), (("txt",), "PLAIN"),
    (("docx",), "DOCUMENT"), (("doc",), "MS_WORD"), (("odt",), "OPEN_DOC"),
    (("xlsx",), "SHEET"), (("xls",), "EXCEL"), (("ods",), "SHEET_OPEN_OFFICE"),
    (("ppt",), "POWERPOINT"), (("pptx",), "PRESENTATION"), (("odp",), "OPEN_PRESENTATION"),
)
MAX_ATTACHMENTS = 10                 # MessageThreadFragment.MAX_NUMBER_OF_ATTACHMENTS
MAX_ATTACHMENT_BYTES = 5 * 1024000   # PickFileAttachmentUseCase: fil >= 5 "MB" blir avvist


def _attachments(items) -> list[dict]:
    """Vedlegg som appens AttachmentRequest: {name, mimeType, dataBase64}."""
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError("attachments må vere ei liste med {name, dataBase64}.")
    if len(items) > MAX_ATTACHMENTS:
        raise ValueError(f"Høgst {MAX_ATTACHMENTS} vedlegg.")
    out = []
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"name", "dataBase64"}
                or not isinstance(item["name"], str) or not item["name"].strip()
                or not isinstance(item["dataBase64"], str)):
            raise ValueError("Kvart vedlegg må ha name og dataBase64.")
        name = item["name"].strip()
        if any(c in name for c in "/\\\0") or name in (".", ".."):
            raise ValueError("Ugyldig filnamn i vedlegg.")
        extension = name.split(".")[-1].lower() if "." in name else ""
        mime = next((m for keys, m in ATTACHMENT_TYPES
                     if extension and any(k in extension for k in keys)), None)
        if mime is None:
            raise ValueError(f"Filtypen til {name} er ikkje støtta av Vigilo-appen.")
        try:
            data = base64.b64decode(item["dataBase64"], validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"dataBase64 for {name} er ikkje gyldig base64.") from None
        if not data:
            raise ValueError(f"Vedlegget {name} er tomt.")
        if len(data) >= MAX_ATTACHMENT_BYTES:
            raise ValueError(f"Vedlegget {name} er for stort (grense {MAX_ATTACHMENT_BYTES} byte).")
        out.append({"name": name, "mimeType": mime,
                    "dataBase64": base64.b64encode(data).decode("ascii")})
    return out


def _pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    parts = [(page.extract_text() or "").strip() for page in reader.pages]
    return "\n\n".join(p for p in parts if p).strip()


def _docx_to_text(data: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts).strip()


def _attachment_to_text(data: bytes, mime: str, name: str | None) -> str | None:
    """Trekk ut tekst fra et vedlegg, eller None for formater vi ikke leser."""
    n = (name or "").lower()
    if mime == "application/pdf" or n.endswith(".pdf"):
        return _pdf_to_text(data)
    if "wordprocessingml" in mime or n.endswith(".docx"):
        return _docx_to_text(data)
    if mime.startswith("text/"):
        return data.decode("utf-8", "replace")
    return None


class VigiloClient:
    def __init__(self, store: TokenStore | None = None):
        self._read_context = threading.local()
        self._read_cache = ReadCache()
        self._store = store or TokenStore()
        self._http = android_client(API_BASE, app_api=True)
        self._web = LoggedClient(origin="web", base_url=WEB_API_BASE, timeout=30)

    def _headers(self, force_refresh: bool = False) -> dict:
        return {
            "Authorization": f"Bearer {self._access_token(force_refresh)}",
            "appVersion": APP_VERSION,
        }

    def _access_token(self, force_refresh=False):
        budget = getattr(self._read_context, "budget", None)
        if budget is None:
            return self._store.access_token(force_refresh)
        deadline, stopped = budget
        self._read_options()
        previous_phase = getattr(self._read_context, "phase", "scan")
        self._read_context.phase = "auth"
        try:
            with auth_budget(min(deadline, time.monotonic() + 15.0)):
                token = self._store.access_token(force_refresh)
        except AuthLockTimeout:
            self._read_context.phase = "auth_lock"
            raise
        self._read_options()
        self._read_context.phase = previous_phase
        return token

    def _search_diagnostics(self, started, default_phase):
        phase = getattr(self._read_context, "phase", default_phase)
        return f"phase={phase}, elapsed_s={time.monotonic() - started:.3f}; "

    def _web_headers(self, force_refresh: bool = False) -> dict:
        # Web-API-et fester bare Authorization-header; ingen appVersion/userId.
        return {"Authorization": f"Bearer {self._access_token(force_refresh)}"}

    @property
    def user_id(self) -> str:
        return user_id_from_jwt(self._store.access_token())

    @contextmanager
    def _search_reads(self, deadline, stopped):
        previous = getattr(self._read_context, "budget", None)
        self._read_context.budget = (deadline, stopped)
        self._read_context.phase = "scan"
        try:
            yield
        finally:
            self._read_context.budget = previous

    def _read_options(self):
        budget = getattr(self._read_context, "budget", None)
        if budget is None:
            return {}
        deadline, stopped = budget
        remaining = deadline - time.monotonic()
        if stopped.is_set() or remaining <= 0:
            raise SearchIncomplete("Tidsbudsjettet er brukt opp; søket er ikkje komplett.")
        return {"timeout": httpx.Timeout(
            connect=min(5.0, remaining), read=min(15.0, remaining),
            write=min(5.0, remaining), pool=min(5.0, remaining))}

    def get(self, path: str, params: dict | None = None,
            headers: dict[str, str] | None = None) -> httpx.Response:
        """Rått GET-kall med auth og retry ved 401. Brukes også til kartlegging.

        Ekstra headers gjelder bare dette endepunktet og kan ikke overstyre autentisering.
        """
        if is_filestorage(path):
            return self._http.get(path, params=params, **self._read_options())
        extra = {k: v for k, v in (headers or {}).items()
                 if k.lower() not in {"authorization", "appversion"}}
        r = self._http.get(path, params=params, headers={**extra, **self._headers()},
                           **self._read_options())
        if r.status_code == 401:
            r = self._http.get(path, params=params,
                               headers={**extra, **self._headers(force_refresh=True)},
                               **self._read_options())
        return r

    @contextmanager
    def fresh_reads(self, force_refresh: bool = True):
        """Bypass response reuse, including nested reads on this thread."""
        previous = getattr(self._read_context, "force_refresh", False)
        self._read_context.force_refresh = previous or force_refresh
        try:
            yield
        finally:
            self._read_context.force_refresh = previous

    def get_json(self, path: str, params: dict | None = None, *, force_refresh: bool = False,
                 headers: dict[str, str] | None = None):
        def load():
            r = self.get(path, params=params, headers=headers)
            if r.status_code == 401:
                raise AuthError("Fortsatt 401 etter token-fornyelse — logg inn på nytt gjennom gateway-admin.")
            r.raise_for_status()
            return r.json()

        # Deliberately exclude exploration, authentication, web and file endpoints.
        # Thread details stay live: the app revalidates them on every open, and
        # pages shift when a message arrives, so a fresh first page combined with
        # an older cached page could silently skip a message.
        cacheable = not headers and (
            path in {"/api/children", "/api/message-threads"}
            or re.fullmatch(r"/api/message-threads/[^/]+/participants", path))
        if not cacheable:
            return load()
        self._read_options()
        identity = hashlib.sha256(self._access_token().encode()).hexdigest()
        key = (identity, path, json.dumps(params or {}, sort_keys=True, separators=(",", ":")))
        bypass = force_refresh or getattr(self._read_context, "force_refresh", False)
        loaded = []
        value = self._read_cache.read(key, lambda: loaded.append(True) or load(),
                                      bypass=bypass, check=self._read_options)
        if not loaded:
            self._read_context.cached_reads = self.cached_reads() + 1
        return value

    def cached_reads(self) -> int:
        """Responses this thread has received without its own HTTP request."""
        return getattr(self._read_context, "cached_reads", 0)

    def web_get(self, path: str, params: dict | None = None) -> httpx.Response:
        """Rått GET mot web-foreldreportalen med auth og retry ved 401."""
        r = self._web.get(path, params=params, headers=self._web_headers())
        if r.status_code == 401:
            r = self._web.get(path, params=params, headers=self._web_headers(force_refresh=True))
        return r

    def web_get_json(self, path: str, params: dict | None = None):
        r = self.web_get(path, params=params)
        if r.status_code == 401:
            raise AuthError(
                "401 fra web-API-et. Enten er tokenet utløpt (opne gateway-admin), "
                "eller så aksepterer ikke web-API-et app-tokenet — se README."
            )
        r.raise_for_status()
        return r.json()

    # --- Kjente endepunkter ---------------------------------------------

    def _write_json(
        self, method: str, path: str, payload: dict | None = None, *,
        headers: dict[str, str] | None = None, retry_401: bool = False,
        outcome: str = "Handlingen kan være utført. Kontroller gjeldende tilstand",
    ) -> httpx.Response:
        """Skriv uten redirects/retries; 401-fornyelse velges per operasjon.

        None betyr ingen body; {} betyr et tomt JSON-objekt. Ekstra headers
        gjelder bare dette endepunktet og kan ikke overstyre autentisering.
        """
        if method not in {"POST", "PUT", "DELETE"}:
            raise ValueError("Skriveverb må være POST, PUT eller DELETE.")
        # Invalidate before and after every attempted write, even an unknown outcome.
        self._read_cache.clear()
        def request(force_refresh: bool = False) -> httpx.Response:
            request_headers = {k: v for k, v in (headers or {}).items()
                               if k.lower() not in {"authorization", "appversion"}}
            request_headers.update(self._headers(force_refresh))
            if payload is not None:
                request_headers["Content-Type"] = JSON_CONTENT_TYPE
            return self._http.request(
                method, path, content=android_json(payload) if payload is not None else None,
                headers=request_headers, follow_redirects=False,
            )
        try:
            response = request()
            if response.status_code == 401 and retry_401:
                response = request(force_refresh=True)
        except httpx.TransportError:
            self._read_cache.clear()
            raise WriteOutcomeUnknown(
                f"Ukjent resultat: {outcome} før et nytt forsøk; ikke send automatisk på nytt."
            ) from None
        self._read_cache.clear()
        correlation_id = response.headers.get("X-Correlation-Id", "")
        correlation = (f" Korrelasjons-ID: {correlation_id}."
                       if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", correlation_id) else "")
        if response.status_code == 401:
            raise AuthError("401 fra Vigilo — logg inn på nytt gjennom gateway-admin." + correlation)
        if 300 <= response.status_code < 400 or response.status_code >= 500:
            raise WriteOutcomeUnknown(
                f"Vigilo svarte HTTP {response.status_code}. {outcome} før et nytt forsøk; "
                "ikke send automatisk på nytt." + correlation
            )
        if not 200 <= response.status_code < 300:
            raise httpx.HTTPStatusError(
                f"Vigilo avviste skrivekallet med HTTP {response.status_code}." + correlation,
                request=response.request, response=response,
            )
        return response

    def _post_absence(self, path: str, payload: dict) -> None:
        self._write_json(
            "POST", path, payload, retry_401=True,
            outcome="Fraværet kan være registrert. Kontroller fraværsoversikten",
        )

    def absence_codes(self, organizational_unit_id: str) -> list:
        """Aktive fraværskoder for den valgte barnehagen."""
        if not organizational_unit_id.strip():
            raise ValueError("organizational_unit_id må være utfylt.")
        data = self.get_json("/api/absencecodes", params={
            "organizationalUnitIds": organizational_unit_id,
        })
        return [code for item in data["items"]
                if item["organizationalUnitId"] == organizational_unit_id
                for code in item.get("codes") or [] if not code.get("isDeleted")]

    def register_childcare_absence(
        self, child_id: str, organizational_unit_id: str, from_date: str,
        to_date: str, absence_code_id: str, note: str | None = None,
    ) -> dict:
        """Barnehagefravær med enhetens aktive kode og valgfri merknad."""
        for field, value in (("child_id", child_id), ("organizational_unit_id", organizational_unit_id),
                             ("absence_code_id", absence_code_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} må være utfylt.")
        if note is not None and not isinstance(note, str):
            raise ValueError("note må være tekst eller null.")
        start, end = _absence_dates(from_date, to_date)
        selected = next((code for code in self.absence_codes(organizational_unit_id)
                         if code["id"] == absence_code_id), None)
        if selected is None:
            raise ValueError("Velg en aktiv fraværskode fra absence_codes for denne barnehagen.")
        payload = {
            "childId": child_id, "organizationalUnitId": organizational_unit_id,
            "fromDate": start, "toDate": end, "absenceCodeId": absence_code_id,
        }
        if note is not None:
            payload["note"] = note
        self._post_absence("/api/absences", payload)
        return {
            "status": "registered", "childId": child_id,
            "organizationalUnitId": organizational_unit_id,
            "fromDate": from_date, "toDate": to_date,
            "absenceCode": {"id": selected["id"], "name": selected["name"]}, "note": note,
        }

    def _delete_absence(self, absence_id: str, unit: str, verify_tool: str) -> None:
        """DELETE /api/absences/{id}?organizationalUnitId= (appens deleteAbsence)."""
        self._write_json(
            "DELETE", f"/api/absences/{quote(absence_id, safe='')}?"
            + urlencode({"organizationalUnitId": unit}), retry_401=True,
            outcome=f"Fråværet kan vere sletta. Kontroller {verify_tool}",
        )

    # --- Skulefråvær: lesing og endring --------------------------------
    # Appen (EditAbsenceBottomSheetViewModel): endring berre når isEditable og
    # ikkje ei fråværsmelding frå skulen; PUT med yyyy-MM-dd og eksklusiv toDate.

    def school_absences(self, child_id: str) -> dict:
        """Skulefråvær for barnet (første side frå Vigilo, opptil 50 fråvær totalt)."""
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        child = next((c for c in self.get_children()
                      if isinstance(c, dict) and c.get("childId") == child_id), None)
        if child is None:
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        if not any(isinstance(u, dict) and u.get("type") == "school"
                   for u in child.get("organizationalUnits") or []):
            raise ValueError("Barnet har inga skuleeining.")
        data = self.get_json("/api/student-absences", params={
            "studentIds": child_id, "pageSize": 50, "includeAfterSchoolAbsences": "false"})
        items = data.get("absences") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("Ugyldig svar frå Vigilo for fråvær.")
        out = []
        for item in items:
            if not (isinstance(item, dict) and item.get("absenceType") == "school"
                    and item.get("childId") == child_id):
                continue
            start, end = (str(item.get(k) or "")[:10] for k in ("fromDate", "toDate"))
            try:
                last = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
            except ValueError:
                last = None
            out.append({
                "absenceId": item.get("absenceId"),
                "organizationalUnitId": item.get("organizationalUnitId"),
                "fromDate": start or None, "lastDay": last,
                "canEdit": self._school_absence_editable(item),
                "fromSchool": item.get("messageThreadType") == "absenceNotificationMessage",
                "messageThreadId": item.get("relatedMessageThreadId"),
                "lastReplyDate": item.get("lastReplyDate"),
                "timeCreated": item.get("timeCreated"),
            })
        return {"childId": child_id, "absences": out}

    @staticmethod
    def _school_absence_editable(item: dict) -> bool:
        return (item.get("isEditable") is True
                and item.get("messageThreadType") != "absenceNotificationMessage")

    def update_student_absence(
        self, child_id: str, absence_id: str, from_date: str, to_date: str,
    ) -> dict:
        """Endre perioden for skulefråvær (PUT /api/student-absences/{id})."""
        if not isinstance(absence_id, str) or not absence_id.strip():
            raise ValueError("absence_id må vere utfylt.")
        _absence_dates(from_date, to_date)          # same kontroll som ved oppretting
        start = date.fromisoformat(from_date)
        end = date.fromisoformat(to_date) + timedelta(days=1)
        listed = next((a for a in self.school_absences(child_id)["absences"]
                       if a["absenceId"] == absence_id), None)
        if listed is None or not listed["organizationalUnitId"]:
            raise ValueError("Fann ikkje fråværet for barnet; bruk absenceId frå "
                             "list_school_absences.")
        unit = listed["organizationalUnitId"]
        detail = self.get_json(f"/api/student-absences/{quote(absence_id, safe='')}",
                               params={"organizationalUnitId": unit})
        # Detaljsvaret har barnet i student.id, ikkje childId (live 2026-10-31).
        student = detail.get("student") if isinstance(detail, dict) else None
        if not isinstance(student, dict) or student.get("id") != child_id:
            raise ValueError("Fråværet høyrer ikkje til barnet.")
        if not self._school_absence_editable(detail):
            raise ValueError("Vigilo tillèt ikkje å endre dette fråværet (isEditable=false "
                             "eller fråværsmelding frå skulen).")
        payload = {"organizationalUnitId": unit,
                   "fromDate": start.isoformat(), "toDate": end.isoformat()}
        try:
            self._write_json(
                "PUT", f"/api/student-absences/{quote(absence_id, safe='')}", payload,
                retry_401=True,
                outcome="Fråværet kan vere endra. Kontroller list_school_absences",
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 400:
                raise
            # Appen tolkar alle 400 her som overlapp (ParseEditAbsenceErrorUseCase).
            raise ValueError("Vigilo avviste endringa: perioden overlappar eit anna "
                             "fråvær.") from None
        return {
            "status": "updated", "childId": child_id, "absenceId": absence_id,
            "previous": {"fromDate": listed["fromDate"], "lastDay": listed["lastDay"]},
            "fromDate": from_date, "toDate": to_date,
            # Live 2026-10-31: Vigilo gir fråværet ny absenceId ved kvar endring.
            "verify": "Vigilo gir fråværet ny absenceId; hent han med list_school_absences.",
        }

    # --- Skulefråvær: tråd og svar --------------------------------------
    # Appen (AbsenceThreadViewModel, AbsenceCapabilitiesKt): tråden er
    # relatedMessageThreadId; svar berre når isReplyDisabled=false og fråværet
    # ikkje er ei fråværsmelding frå skulen. Svaret har ingen einingsparameter.

    def _absence_thread_context(self, child_id: str, absence_id: str) -> dict:
        if not isinstance(absence_id, str) or not absence_id.strip():
            raise ValueError("absence_id må vere utfylt.")
        listed = next((a for a in self.school_absences(child_id)["absences"]
                       if a["absenceId"] == absence_id), None)
        if listed is None or not listed["organizationalUnitId"]:
            raise ValueError("Fann ikkje fråværet for barnet; bruk absenceId frå "
                             "list_school_absences.")
        unit = listed["organizationalUnitId"]
        detail = self.get_json(f"/api/student-absences/{quote(absence_id, safe='')}",
                               params={"organizationalUnitId": unit})
        student = detail.get("student") if isinstance(detail, dict) else None
        if not isinstance(student, dict) or student.get("id") != child_id:
            raise ValueError("Fråværet høyrer ikkje til barnet.")
        thread_id = detail.get("relatedMessageThreadId")
        if not isinstance(thread_id, str) or not thread_id.strip() or thread_id in (".", ".."):
            raise ValueError("Fråværet har ingen meldingstråd.")
        return {"unit": unit, "detail": detail, "threadId": thread_id}

    def _absence_thread_page(self, child_id: str, absence_id: str, unit: str,
                             thread_id: str, page_id: int | None) -> dict:
        params = {"organizationalUnitId": unit, "pageSize": 20}
        if page_id is not None:
            if type(page_id) is not int or page_id < 1:
                raise ValueError("page_id må vere eit positivt heiltal.")
            params["pageId"] = page_id
        thread = self.get_json(
            f"/api/student-absence-message-threads/{quote(thread_id, safe='')}", params=params)
        child = thread.get("child") if isinstance(thread, dict) else None
        if (not isinstance(child, dict) or child.get("id") != child_id
                or thread.get("absenceId") != absence_id):
            raise ValueError("Meldingstråden høyrer ikkje til fråværet for barnet.")
        return thread

    @staticmethod
    def _absence_reply_allowed(detail: dict, thread: dict) -> bool:
        return (detail.get("isReplyDisabled") is False and thread.get("isReplyDisabled") is False
                and detail.get("messageThreadType") != "absenceNotificationMessage"
                and detail.get("isMessageThreadDeleted") is not True
                and not thread.get("absenceDeletedAt"))

    def absence_thread(self, child_id: str, absence_id: str, page_id: int | None = None) -> dict:
        """Meldingstråden til eit skulefråvær (GET /api/student-absence-message-threads/{id})."""
        context = self._absence_thread_context(child_id, absence_id)
        thread = self._absence_thread_page(child_id, absence_id, context["unit"],
                                           context["threadId"], page_id)
        messages = []
        for item in thread.get("messages") or []:
            if not isinstance(item, dict):
                continue
            sender = item.get("sender") if isinstance(item.get("sender"), dict) else {}
            person = sender.get("person") if isinstance(sender.get("person"), dict) else {}
            name = " ".join(str(person.get(k)) for k in ("firstName", "lastName")
                            if person.get(k)) or None
            messages.append({
                "id": item.get("id"), "type": item.get("type"),
                "createdAt": item.get("createdAt"), "sender": name,
                "title": item.get("title"), "text": item.get("text"),
                "attachmentCount": len(item.get("attachments") or []),
            })
        return {
            "childId": child_id, "absenceId": absence_id,
            "messageThreadId": context["threadId"], "pageId": thread.get("pageId"),
            "numberOfParticipants": thread.get("numberOfParticipants"),
            "canReply": self._absence_reply_allowed(context["detail"], thread),
            "messages": messages,
        }

    def reply_absence_thread(self, child_id: str, absence_id: str, body: str,
                             attachments: list[dict] | None = None) -> dict:
        """Svar i meldingstråden til eit skulefråvær, eventuelt med vedlegg."""
        if not isinstance(body, str) or not body.strip():
            raise ValueError("body må vere utfylt.")
        files = _attachments(attachments)
        context = self._absence_thread_context(child_id, absence_id)
        thread = self._absence_thread_page(child_id, absence_id, context["unit"],
                                           context["threadId"], None)
        if not self._absence_reply_allowed(context["detail"], thread):
            raise ValueError("Vigilo tillèt ikkje svar i denne fråværstråden "
                             "(isReplyDisabled, fråværsmelding frå skulen eller sletta).")
        self._post_message(
            f"/api/student-absence-message-threads/{quote(context['threadId'], safe='')}/reply",
            {"body": body, "attachments": files})
        return {"status": "sent", "childId": child_id, "absenceId": absence_id,
                "messageThreadId": context["threadId"],
                "attachments": [f["name"] for f in files],
                "verify": "Kontroller svaret med get_absence_thread."}

    # --- Samtykke (app-API) --------------------------------------------
    # Appen (ConsentDetailsViewModel): eige svar er consents[] der
    # legalGuardian.person = innlogga brukar. Godta = POST /api/consents
    # {childPersonId, consentFormId}. Nei = PUT /api/consents/{id}/revoke på
    # eige samtykke, berre når det har id (er godtatt); utan tidlegare svar
    # sender appen ingenting for nei.

    @staticmethod
    def _html_text(value) -> str | None:
        if not isinstance(value, str):
            return None
        text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", "\n", value)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
        return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()

    def _consent_units(self, child_id: str, organizational_unit_id: str | None) -> list[str]:
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        child = next((c for c in self.get_children()
                      if isinstance(c, dict) and c.get("childId") == child_id), None)
        if child is None:
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        units = [u.get("id") for u in child.get("organizationalUnits") or []
                 if isinstance(u, dict) and u.get("type") in ("school", "childcare")
                 and isinstance(u.get("id"), str)]
        if organizational_unit_id:
            if organizational_unit_id not in units:
                raise ValueError("organizational_unit_id er ikkje ei skule- eller "
                                 "barnehageeining for barnet.")
            return [organizational_unit_id]
        return units

    def _my_consent(self, form: dict) -> dict | None:
        me = self.user_id
        return next((c for c in form.get("consents") or []
                     if isinstance(c, dict) and isinstance(c.get("legalGuardian"), dict)
                     and isinstance(c["legalGuardian"].get("person"), dict)
                     and c["legalGuardian"]["person"].get("id") == me), None)

    def _consent_summary(self, form: dict, unit: str | None) -> dict:
        mine = self._my_consent(form)
        my_status = (mine or {}).get("status") or "noResponse"
        others = []
        for c in form.get("consents") or []:
            if not isinstance(c, dict) or c is mine:
                continue
            guardian = c.get("legalGuardian") if isinstance(c.get("legalGuardian"), dict) else {}
            person = guardian.get("person") if isinstance(guardian.get("person"), dict) else {}
            name = " ".join(str(person.get(k)) for k in ("firstName", "lastName")
                            if person.get(k)) or None
            others.append({"name": name, "status": c.get("status")})
        return {
            "consentFormId": form.get("id"), "organizationalUnitId": unit,
            "description": self._html_text(form.get("description")),
            "formStatus": form.get("status"), "isRead": form.get("isRead"),
            "myStatus": my_status, "otherGuardians": others,
            "canGive": mine is not None and my_status != "accepted",
            "canRevoke": mine is not None and my_status == "accepted" and bool(mine.get("id")),
            "updatedAt": form.get("updatedAt"),
        }

    def list_consents(self, child_id: str, organizational_unit_id: str | None = None) -> dict:
        """Samtykkeskjema for barnet med eige svar (GET /api/consent-forms)."""
        out = []
        for unit in self._consent_units(child_id, organizational_unit_id):
            data = self.get_json("/api/consent-forms", params={
                "childPersonId": child_id, "organizationalUnitId": unit})
            forms = data.get("consentForms") if isinstance(data, dict) else None
            if not isinstance(forms, list):
                raise ValueError("Ugyldig svar frå Vigilo for samtykke.")
            info = data.get("consentInformation") if isinstance(data, dict) else None
            out.append({
                "organizationalUnitId": unit,
                "information": self._html_text((info or {}).get("text")),
                "forms": [self._consent_summary(f, unit) for f in forms if isinstance(f, dict)],
            })
        return {"childId": child_id, "units": out}

    def _consent_form(self, child_id: str, consent_form_id: str) -> dict:
        if not isinstance(consent_form_id, str) or not consent_form_id.strip():
            raise ValueError("consent_form_id må vere utfylt.")
        self._consent_units(child_id, None)
        form = self.get_json("/api/consents", params={
            "childPersonId": child_id, "consentFormId": consent_form_id})
        if not isinstance(form, dict) or form.get("id") != consent_form_id:
            raise ValueError("Fann ikkje samtykkeskjemaet for barnet; bruk consentFormId "
                             "frå list_consents.")
        if self._my_consent(form) is None:
            raise ValueError("Du står ikkje som føresett på dette samtykkeskjemaet.")
        return form

    def give_consent(self, child_id: str, consent_form_id: str) -> dict:
        """Gi samtykke for barnet (POST /api/consents)."""
        summary = self._consent_summary(self._consent_form(child_id, consent_form_id), None)
        if not summary["canGive"]:
            raise ValueError("Du har alt gitt dette samtykket.")
        self._write_json(
            "POST", "/api/consents",
            {"childPersonId": child_id, "consentFormId": consent_form_id}, retry_401=True,
            outcome="Samtykket kan vere gitt. Kontroller list_consents")
        return {"status": "accepted", "childId": child_id, "consentFormId": consent_form_id,
                "verify": "Kontroller myStatus med list_consents."}

    def revoke_consent(self, child_id: str, consent_form_id: str) -> dict:
        """Trekk tilbake eit gitt samtykke (PUT /api/consents/{id}/revoke)."""
        form = self._consent_form(child_id, consent_form_id)
        summary = self._consent_summary(form, None)
        if not summary["canRevoke"]:
            raise ValueError("Berre eit gitt samtykke kan trekkjast tilbake. Utan tidlegare "
                             "svar registrerer appen ikkje noko nei.")
        consent_id = self._my_consent(form)["id"]
        self._write_json(
            "PUT", f"/api/consents/{quote(str(consent_id), safe='')}/revoke", None,
            retry_401=True, outcome="Samtykket kan vere trekt tilbake. Kontroller list_consents")
        return {"status": "revoked", "childId": child_id, "consentFormId": consent_form_id,
                "verify": "Kontroller myStatus med list_consents."}

    # --- Markere som lest/sett (L1) --------------------------------------
    # Appen sender berre «lest» (isRead=true) og aldri «ulest». Lesing gjennom
    # andre verktøy markerer ingenting; dette er einaste vegen.

    READ_KINDS = ("message_thread", "absence", "post", "routine", "consent_form")

    def mark_read(self, kind: str, ids: list[str], child_id: str | None = None) -> dict:
        """Marker meldingstråd, skulefråvær, oppslag, rutine eller samtykkeskjema som lest."""
        if kind not in self.READ_KINDS:
            raise ValueError("kind må vere ein av " + ", ".join(self.READ_KINDS) + ".")
        if (not isinstance(ids, list) or not ids
                or not all(isinstance(i, str) and i.strip() and i not in (".", "..") for i in ids)):
            raise ValueError("ids må vere ei ikkje-tom liste med ID-ar.")
        if len(set(ids)) != len(ids):
            raise ValueError("ids kan ikkje innehalde same ID fleire gonger.")
        # Appen markerer éin tråd/eitt fråvær/eitt oppslag om gongen.
        if kind in ("message_thread", "absence", "post") and len(ids) != 1:
            raise ValueError(f"{kind} tek nøyaktig éin ID per kall, som i appen.")
        if len(ids) > 50:
            raise ValueError("Høgst 50 ID-ar per kall.")
        outcome = "Markeringa kan vere lagra. Kontroller isSeen/isRead"
        if kind == "message_thread":
            thread = self.get_thread(ids[0])
            if not isinstance(thread, dict) or thread.get("threadUid") != ids[0]:
                raise ValueError("Fann ikkje meldingstråden; bruk threadUid frå list_message_threads.")
            self._write_json("PUT", f"/api/messages/threads/{quote(ids[0], safe='')}/read-status",
                             {"isRead": True}, retry_401=True, outcome=outcome)
        elif kind == "absence":
            listed = next((a for a in self.school_absences(child_id or "")["absences"]
                           if a["absenceId"] == ids[0]), None)
            if listed is None or not listed["organizationalUnitId"]:
                raise ValueError("Fann ikkje fråværet for barnet; bruk absenceId frå "
                                 "list_school_absences.")
            self._write_json(
                "PUT", f"/api/student-absences/{quote(ids[0], safe='')}/read-status?"
                + urlencode({"organizationalUnitId": listed["organizationalUnitId"]}),
                {"isRead": True}, retry_401=True, outcome=outcome)
        elif kind == "post":
            if not isinstance(child_id, str) or not child_id.strip():
                raise ValueError("child_id må vere utfylt for oppslag.")
            post = self.get_json(f"/api/posts/{quote(ids[0], safe='')}")
            if (not isinstance(post, dict) or post.get("id") != ids[0]
                    or child_id not in (post.get("childIds") or [])):
                raise ValueError("Fann ikkje oppslaget for barnet; bruk id frå news_feed.")
            self._write_json("POST", "/api/post-viewings", {"postIds": ids},
                             retry_401=True, outcome=outcome)
        elif kind == "routine":
            for routine_id in ids:
                routine = self.get_json(f"/api/routines/{quote(routine_id, safe='')}")
                if not isinstance(routine, dict) or routine.get("id") != routine_id:
                    raise ValueError("Fann ikkje rutina; bruk id frå news_feed (type routine).")
            self._write_json("POST", "/api/routine-viewings", {"routineIds": ids},
                             retry_401=True, outcome=outcome)
        else:
            known = {f["consentFormId"] for unit in self.list_consents(child_id or "")["units"]
                     for f in unit["forms"]}
            if any(i not in known for i in ids):
                raise ValueError("Fann ikkje samtykkeskjemaet for barnet; bruk consentFormId "
                                 "frå list_consents.")
            self._write_json("POST", "/api/consent-form-viewings",
                             {"clientPersonId": child_id, "consentFormIds": ids},
                             retry_401=True, outcome=outcome)
        return {"status": "marked_read", "kind": kind, "ids": ids, "childId": child_id}

    # --- Profilbilete (V3) -----------------------------------------------
    # Appen (UploadProfilePictureUseCase): POST /api/current-user/profile-picture
    # med {originalImage, croppedImage}, kvar {name, mimeType: "image/jpeg",
    # dataBase64}. Appen lagar utsnittet sjølv; her må brukaren levere begge.

    @staticmethod
    def _profile_image(item, field: str) -> dict:
        files = _attachments([item]) if isinstance(item, dict) else None
        if not files or files[0]["mimeType"] != "IMAGE_JPEG":
            raise ValueError(f"{field} må vere eit JPEG-bilete {{name, dataBase64}} (.jpg/.jpeg).")
        if not base64.b64decode(files[0]["dataBase64"]).startswith(b"\xff\xd8\xff"):
            raise ValueError(f"{field} er ikkje eit JPEG-bilete.")
        return {"name": files[0]["name"], "mimeType": "image/jpeg",
                "dataBase64": files[0]["dataBase64"]}

    def set_profile_picture(self, original_image: dict, cropped_image: dict) -> dict:
        """Byt profilbiletet til den innlogga brukaren (synleg for skule og barnehage)."""
        payload = {"originalImage": self._profile_image(original_image, "original_image"),
                   "croppedImage": self._profile_image(cropped_image, "cropped_image")}
        self._write_json("POST", "/api/current-user/profile-picture", payload, retry_401=True,
                         outcome="Profilbiletet kan vere bytt. Kontroller i appen")
        return {"status": "updated", "originalImage": payload["originalImage"]["name"],
                "croppedImage": payload["croppedImage"]["name"]}

    # --- Barnehagefråvær: lesing og sletting ----------------------------
    # Appen: GET api/absences?childIds=&pageSize= og detaljar
    # GET api/absences/{id}?organizationalUnitId=; slett når isDeletable.

    def childcare_absences(self, child_id: str) -> dict:
        """Barnehagefråvær for barnet, nyaste først (første side, opptil 50)."""
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        child = next((c for c in self.get_children()
                      if isinstance(c, dict) and c.get("childId") == child_id), None)
        if child is None:
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        # Vigilo svarer HTTP 500 for barn utan barnehage (live 2026-10-31).
        if not any(isinstance(u, dict) and u.get("type") == "childcare"
                   for u in child.get("organizationalUnits") or []):
            raise ValueError("Barnet har inga barnehageeining.")
        data = self.get_json("/api/absences", params={"childIds": child_id, "pageSize": 50})
        items = data.get("absences") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("Ugyldig svar frå Vigilo for fråvær.")
        out = []
        for item in items:
            if not (isinstance(item, dict) and item.get("childId") == child_id):
                continue
            start, end = (str(item.get(k) or "")[:10] for k in ("fromDate", "toDate"))
            try:
                # Eksklusiv toDate som ved registrering: siste dag er dagen før.
                last = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
            except ValueError:
                last = None
            code = item.get("absenceCode") if isinstance(item.get("absenceCode"), dict) else {}
            out.append({
                "absenceId": item.get("absenceId"),
                "organizationalUnitId": item.get("organizationalUnitId"),
                "fromDate": start or None, "lastDay": last,
                "absenceCode": code.get("name"), "note": item.get("note"),
                "isDeletable": item.get("isDeletable") is True,
                "registeredTime": item.get("registeredTime"),
            })
        return {"childId": child_id, "absences": out}

    def delete_childcare_absence(self, child_id: str, absence_id: str) -> dict:
        """Slett barnehagefråvær når appen ville tillate det (isDeletable)."""
        if not isinstance(absence_id, str) or not absence_id.strip():
            raise ValueError("absence_id må vere utfylt.")
        listed = next((a for a in self.childcare_absences(child_id)["absences"]
                       if a["absenceId"] == absence_id), None)
        if listed is None or not listed["organizationalUnitId"]:
            raise ValueError("Fann ikkje fråværet for barnet; bruk absenceId frå "
                             "list_childcare_absences.")
        unit = listed["organizationalUnitId"]
        detail = self.get_json(f"/api/absences/{quote(absence_id, safe='')}",
                               params={"organizationalUnitId": unit})
        if not isinstance(detail, dict) or detail.get("childId") != child_id:
            raise ValueError("Fråværet høyrer ikkje til barnet.")
        if detail.get("isDeletable") is not True:
            raise ValueError("Vigilo tillèt ikkje å slette dette fråværet (isDeletable=false).")
        self._delete_absence(absence_id, unit, "list_childcare_absences")
        return {
            "status": "deleted", "childId": child_id, "absenceId": absence_id,
            "fromDate": listed["fromDate"], "lastDay": listed["lastDay"],
            "verify": "Kontroller med list_childcare_absences.",
        }

    # --- SFO-fråvær ---------------------------------------------------
    # Kartlagt frå Android 3.3.0-4 (CreateAbsenceViewModel.submitForOrgUnit):
    # éi registrering per vald SFO-eining, berre datoar og valfri merknad.
    SFO_ABSENCE_ERRORS = {
        "absence_dates_overlapped_by_absence":
            "Perioden overlappar eit fråvær som alt er registrert; sjå list_sfo_absences.",
        "absence_dates_overlapped_by_checkin":
            "Barnet er alt sjekka inn på SFO i perioden.",
    }

    def _sfo_unit(self, child_id: str, organizational_unit_id: str | None) -> str:
        units = [u.get("id") for u in self._after_school_units(child_id)]
        if organizational_unit_id:
            if organizational_unit_id not in units:
                raise ValueError("organizational_unit_id er ikkje ei SFO-eining for barnet.")
            return organizational_unit_id
        if not units:
            raise ValueError("Barnet har inga SFO-eining.")
        if len(units) > 1:
            raise ValueError("Barnet har fleire SFO-einingar; oppgi organizational_unit_id.")
        return units[0]

    def sfo_absences(self, child_id: str, organizational_unit_id: str | None = None) -> dict:
        """SFO-fråvær som i appens fråværsliste (student-absences med SFO), nyaste først."""
        unit = self._sfo_unit(child_id, organizational_unit_id)
        data = self.get_json("/api/student-absences", params={
            "studentIds": child_id, "pageSize": 50, "includeAfterSchoolAbsences": "true"})
        items = data.get("absences") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("Ugyldig svar frå Vigilo for fråvær.")
        out = []
        for item in items:
            if not (isinstance(item, dict) and item.get("absenceType") == "afterSchool"
                    and item.get("childId") == child_id
                    and item.get("organizationalUnitId") == unit):
                continue
            start, end = (str(item.get(k) or "")[:10] for k in ("fromDate", "toDate"))
            try:
                # Vigilo lagrar toDate eksklusivt (live): siste dag er dagen før.
                last = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
            except ValueError:
                last = None
            out.append({
                "absenceId": item.get("absenceId"), "fromDate": start or None, "lastDay": last,
                "note": item.get("note"), "isDeletable": item.get("isDeletable") is True,
                "timeCreated": item.get("timeCreated"),
            })
        return {"childId": child_id, "organizationalUnitId": unit, "absences": out}

    def register_sfo_absence(
        self, child_id: str, from_date: str, to_date: str, note: str | None = None,
        organizational_unit_id: str | None = None,
    ) -> dict:
        """SFO-fråvær (POST /api/after-school-absences) med eksklusiv sluttdato."""
        if note is not None and not isinstance(note, str):
            raise ValueError("note må vere tekst eller null.")
        start, end = _absence_dates(from_date, to_date)
        unit = self._sfo_unit(child_id, organizational_unit_id)
        payload = {"childId": child_id, "organizationalUnitId": unit,
                   "fromDate": start, "toDate": end}
        if note is not None:
            payload["note"] = note
        try:
            self._post_absence("/api/after-school-absences", payload)
        except httpx.HTTPStatusError as error:
            codes = self._validation_codes(error.response)
            try:
                body = error.response.json()
            except ValueError:
                body = None
            # ErrorRegisterAbsence har errorCode på toppnivå.
            if isinstance(body, dict) and isinstance(body.get("errorCode"), str):
                codes.append(body["errorCode"])
            known = [self.SFO_ABSENCE_ERRORS[c] for c in codes if c in self.SFO_ABSENCE_ERRORS]
            if known:
                raise ValueError("Vigilo avviste SFO-fråværet: " + known[0]) from None
            codes = [c for c in codes if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", c)]
            if not codes:
                raise
            raise ValueError("Vigilo avviste SFO-fråværet: " + ", ".join(codes) + ".") from None
        return {
            "status": "registered", "childId": child_id, "organizationalUnitId": unit,
            "fromDate": from_date, "toDate": to_date, "note": note,
            "verify": "Kontroller med list_sfo_absences.",
        }

    def delete_sfo_absence(
        self, child_id: str, absence_id: str, organizational_unit_id: str | None = None,
    ) -> dict:
        """Slett SFO-fråvær når appen ville tillate det (isDeletable)."""
        if not isinstance(absence_id, str) or not absence_id.strip():
            raise ValueError("absence_id må vere utfylt.")
        unit = self._sfo_unit(child_id, organizational_unit_id)
        detail = self.get_json(f"/api/after-school-absences/{quote(absence_id, safe='')}",
                               params={"organizationalUnitId": unit})
        # Detaljsvaret har barnet i student.id, ikkje childId (live 2026-10-31).
        student = detail.get("student") if isinstance(detail, dict) else None
        if not isinstance(student, dict) or student.get("id") != child_id:
            raise ValueError("Fråværet høyrer ikkje til barnet; bruk absenceId frå list_sfo_absences.")
        if detail.get("isDeletable") is not True:
            raise ValueError("Vigilo tillèt ikkje å slette dette fråværet (isDeletable=false).")
        self._delete_absence(absence_id, unit, "list_sfo_absences")
        return {
            "status": "deleted", "childId": child_id, "absenceId": absence_id,
            "fromDate": str(detail.get("fromDate") or "")[:10] or None,
            "verify": "Kontroller med list_sfo_absences.",
        }

    def message_contacts(self, child_id: str, organizational_unit_id: str) -> dict:
        """Kontaktgrupper med eksplisitte mottakerverdier for skrivekall."""
        data = self.get_json("/api/messages/contact-list", params={
            "childId": child_id, "organizationalUnitId": organizational_unit_id,
        })
        # Bruk kontaktens id, ikke employeeId. Behold grupper og øvrige felt.
        for key, recipient_type in (
            ("legalGuardians", "legalGuardian"),
            ("relatedEmployees", "employee"), ("otherEmployees", "employee"),
        ):
            for contact in data.get(key) or []:
                contact["recipient"] = {"type": recipient_type, "externalId": contact["id"]}
        for group in data.get("communicationGroups") or []:
            for contact in group.get("employees") or []:
                contact["recipient"] = {"type": "employee", "externalId": contact["id"]}
        return data

    def register_student_absence(
        self, child_id: str, organizational_unit_id: str, from_date: str,
        to_date: str, note: str, title: str, recipients: list[dict[str, str]],
        attachments: list[dict] | None = None,
    ) -> dict:
        """Opprett skolefravær, eventuelt med vedlegg. Ingen automatisk retry ved transportfeil."""
        for field, value in (("child_id", child_id), ("organizational_unit_id", organizational_unit_id),
                             ("note", note), ("title", title)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} må være utfylt.")
        start, end = _absence_dates(from_date, to_date)
        files = _attachments(attachments)
        if not recipients:
            raise ValueError("Velg minst én mottaker fra message_contacts.")
        selected = []
        for recipient in recipients:
            if (set(recipient) != {"type", "externalId"}
                    or recipient["type"] not in {"employee", "legalGuardian"}
                    or not isinstance(recipient["externalId"], str)
                    or not recipient["externalId"].strip()):
                raise ValueError("Mottakere må ha type employee/legalGuardian og externalId fra kontaktlisten.")
            selected.append(dict(recipient))
        payload = {
            "childId": child_id, "organizationalUnitId": organizational_unit_id,
            "fromDate": start, "toDate": end,
            "note": note, "title": title, "attachments": files, "recipients": selected,
        }
        self._post_absence("/api/student-absences", payload)
        return {
            "status": "registered", "childId": child_id,
            "organizationalUnitId": organizational_unit_id,
            "fromDate": from_date, "toDate": to_date, "title": title,
            "recipients": selected,
        }

    def get_children(self, *, force_refresh: bool = False) -> list:
        data = self.get_json("/api/children", force_refresh=force_refresh)
        return data if isinstance(data, list) else data.get("items", [])

    def _post_message(self, path: str, payload: dict) -> None:
        self._write_json(
            "POST", path, payload, retry_401=True,
            outcome="Meldingen kan være sendt. Kontroller meldingstrådene",
        )

    def send_message(
        self, child_id: str, organizational_unit_id: str, title: str, body: str,
        recipients: list[dict[str, str]], attachments: list[dict] | None = None,
    ) -> dict:
        """Ny melding, eventuelt med vedlegg, til eksplisitte kontakter fra valgt barn/enhet."""
        for field, value in (("child_id", child_id), ("organizational_unit_id", organizational_unit_id),
                             ("title", title), ("body", body)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} må være utfylt.")
        files = _attachments(attachments)
        if not isinstance(recipients, list) or not recipients:
            raise ValueError("Velg mottakere fra message_contacts, inkludert minst én ansatt.")
        selected = []
        for recipient in recipients:
            if (not isinstance(recipient, dict) or set(recipient) != {"type", "externalId"}
                    or recipient["type"] not in ("employee", "legalGuardian")
                    or not isinstance(recipient["externalId"], str)
                    or not recipient["externalId"].strip()):
                raise ValueError("Mottakere må ha type employee/legalGuardian og externalId fra kontaktlisten.")
            if not any(r["externalId"] == recipient["externalId"] for r in selected):
                selected.append(dict(recipient))
        if not any(r["type"] == "employee" for r in selected):
            raise ValueError("Minst én lærer/administrasjon må være mottaker.")
        contacts = self.message_contacts(child_id, organizational_unit_id)
        allowed = [c["recipient"] for key in ("relatedEmployees", "otherEmployees", "legalGuardians")
                   for c in contacts.get(key) or []]
        allowed.extend(c["recipient"] for g in contacts.get("communicationGroups") or []
                       for c in g.get("employees") or [])
        if any(r not in allowed for r in selected):
            raise ValueError("Velg mottakere fra kontaktlisten for dette barnet og denne enheten.")
        # Appens use-case legger barnet først; ContactTypeMapper serialiserer
        # CHILD som "client". Mapperen dedupliserer deretter alle på kontakt-ID.
        wire_recipients = [{"type": "client", "externalId": child_id}]
        wire_recipients.extend(r for r in selected if r["externalId"] != child_id)
        self._post_message("/api/messages", {
            "organizationalUnitId": organizational_unit_id, "title": title, "body": body,
            "attachments": files, "recipients": wire_recipients,
        })
        return {"status": "sent", "childId": child_id, "title": title, "recipients": selected,
                "attachments": [f["name"] for f in files]}

    def reply_message(self, thread_uid: str, body: str,
                      attachments: list[dict] | None = None) -> dict:
        """Svar i en eksisterende ordinær meldingstråd, eventuelt med vedlegg."""
        for field, value in (("thread_uid", thread_uid), ("body", body)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} må være utfylt.")
        if thread_uid in (".", ".."):
            raise ValueError("Ugyldig thread_uid.")
        files = _attachments(attachments)
        thread = self.get_thread(thread_uid)
        # Bare ordinært detaljendepunkt kan brukes for svar her. Fravær har
        # egne endepunkter og krever en separat, kartlagt skrivekontrakt.
        if thread.get("threadUid") != thread_uid or "isReplyDisabled" not in thread:
            raise ValueError("Kun en bekreftet ordinær meldingstråd kan besvares.")
        if thread["isReplyDisabled"] is not False:
            raise ValueError("Svar er deaktivert i denne meldingstråden.")
        if thread.get("isDeleted") is True:
            raise ValueError("En slettet meldingstråd kan ikke besvares.")
        self._post_message(f"/api/messages/{quote(thread_uid, safe='')}/reply", {
            "body": body, "attachments": files,
        })
        return {"status": "sent", "threadUid": thread_uid,
                "attachments": [f["name"] for f in files]}

    @staticmethod
    def _paging(page_size: int, page_id: int | None) -> dict:
        if type(page_size) is not int or page_size < 1:
            raise ValueError("page_size må vere eit positivt heiltal.")
        if page_id is not None and (type(page_id) is not int or page_id < 0):
            raise ValueError("page_id må vere eit ikkje-negativt heiltal.")
        return {"pageSize": page_size, **({"pageId": page_id} if page_id is not None else {})}

    def get_message_threads_page(
        self, child_id: str, page_size: int = 50, include_after_school: bool = True,
        page_id: int | None = None,
    ) -> dict:
        """En side med rå metadata, inkludert pageId og siste melding per tråd."""
        return self.get_json("/api/message-threads", params={
            "childIds": child_id, **self._paging(page_size, page_id),
            "unreadMessageThreadsCountOnly": "false",
            "includeAfterSchoolMessages": str(include_after_school).lower(),
        })

    def get_message_threads(
        self, child_id: str, page_size: int = 50, include_after_school: bool = True,
        page_id: int | None = None,
    ) -> list:
        return self.get_message_threads_page(
            child_id, page_size, include_after_school, page_id,
        ).get("messageThreads", [])

    def get_thread(
        self, thread_uid: str, page_size: int = 50, page_id: int | None = None,
    ) -> dict:
        return self.get_json(
            f"/api/messages/threads/{quote(thread_uid, safe='')}",
            params=self._paging(page_size, page_id),
        )

    @staticmethod
    def _search_timeout(timeout_s):
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or timeout_s <= 0 or timeout_s > 120):
            raise ValueError("timeout_s må vere eit tal større enn 0 og høgst 120.")

    def search_message_thread(
        self, thread_uid: str, query: str, page_size: int = 50, max_pages: int = 100,
        timeout_s: float = 45.0,
    ) -> dict:
        """Søk alle detaljsider med et tidsbudsjett; endrer ikke lesestatus."""
        self._search_timeout(timeout_s)
        inherited = getattr(self._read_context, "budget", None)
        deadline, stopped = inherited or (time.monotonic() + timeout_s, threading.Event())
        with self._search_reads(deadline, stopped):
            return self._search_message_thread(thread_uid, query, page_size, max_pages, timeout_s)

    def _search_message_thread(self, thread_uid, query, page_size, max_pages, timeout_s):
        if not isinstance(thread_uid, str) or not thread_uid.strip() or thread_uid in (".", ".."):
            raise ValueError("thread_uid må vere ein gyldig ID.")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query må vere utfylt.")
        self._paging(page_size, None)
        if type(max_pages) is not int or max_pages < 1:
            raise ValueError("max_pages må vere eit positivt heiltal.")
        started = time.monotonic()
        pages_fetched = messages_scanned = 0
        def incomplete(reason):
            return SearchIncomplete(
                f"{reason} Søket er ikkje komplett. max_pages={max_pages}, "
                f"page_size={page_size}, timeout_s={timeout_s}; "
                + self._search_diagnostics(started, "scan") +
                f"pagesFetched={pages_fetched}, messagesScanned={messages_scanned}.")
        query_folded = query.casefold()
        page_id = None
        seen_pages, seen_messages = set(), set()
        matches = []
        for _ in range(max_pages):
            try:
                page = self.get_thread(thread_uid, page_size, page_id)
                self._read_options()
            except SearchIncomplete:
                raise incomplete("Tidsbudsjettet er brukt opp.") from None
            except AuthError:
                raise incomplete("Autentisering feila.") from None
            except httpx.HTTPStatusError as error:
                raise incomplete(f"Vigilo svarte HTTP {error.response.status_code}.") from None
            except httpx.TransportError:
                raise incomplete("Lesekallet feila eller nådde tidsgrensa.") from None
            except ValueError:
                raise incomplete("Ugyldig JSON-respons frå Vigilo.") from None
            pages_fetched += 1
            if (not isinstance(page, dict) or page.get("threadUid") != thread_uid
                    or not isinstance(page.get("messages"), list)):
                raise incomplete("Ugyldig trådside.")
            messages = page["messages"]
            if not messages:
                return {"threadUid": thread_uid, "query": query, "matches": matches,
                        "pagesFetched": pages_fetched, "messagesScanned": messages_scanned,
                        "complete": True}
            returned_page = page.get("pageId")
            if (type(returned_page) is not int or returned_page < 0
                    or returned_page in seen_pages
                    or (page_id is not None and returned_page != page_id)):
                raise incomplete("Ugyldig eller gjenteken pageId.")
            seen_pages.add(returned_page)
            new_messages = 0
            for message in messages:
                if (not isinstance(message, dict) or not isinstance(message.get("id"), str)
                        or not message["id"] or not isinstance(message.get("body"), str)):
                    raise incomplete("Ugyldig melding.")
                if message["id"] in seen_messages:
                    continue
                seen_messages.add(message["id"])
                new_messages += 1
                messages_scanned += 1
                attachments = message.get("attachments") or []
                if (not isinstance(attachments, list)
                        or any(not isinstance(attachment, dict) for attachment in attachments)):
                    raise incomplete("Ugyldige vedlegg.")
                fields = [message["body"], *(attachment.get("name") or "" for attachment in attachments)]
                if any(isinstance(field, str) and query_folded in field.casefold() for field in fields):
                    matches.append({"pageId": returned_page, "message": message})
            if not new_messages:
                raise incomplete("Meldingssida blir gjenteken utan framdrift.")
            page_id = returned_page + 1
        raise incomplete("Sidegrensa er nådd.")


    def message_participants(self, thread_uid: str, child_id: str) -> dict:
        """Deltakere og trådstarter fra appens ordinære meldingstråd."""
        for field, value in (("thread_uid", thread_uid), ("child_id", child_id)):
            if not isinstance(value, str) or not value.strip() or value in (".", ".."):
                raise ValueError(f"{field} må være en gyldig ID.")
        return self.get_json(
            f"/api/message-threads/{quote(thread_uid, safe='')}/participants",
            params={"childPersonId": child_id},
        )

    # --- Hentemeldingar (SFO) ------------------------------------------
    # Kartlagt frå Android 3.3.0-4: appen viser hentemeldingar berre for barn
    # med ei SFO-eining (type afterSchool) og hentar éin kalendermånad om gongen.

    def _after_school_units(self, child_id: str) -> list[dict]:
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        child = next((c for c in self.get_children()
                      if isinstance(c, dict) and c.get("childId") == child_id), None)
        if child is None:
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        return [unit for unit in child.get("organizationalUnits") or []
                if isinstance(unit, dict) and unit.get("type") == "afterSchool"]

    @staticmethod
    def _month_range(month: str | None) -> tuple[str, date, date]:
        """Kalendermånad til appens periode: første dag og første dag neste månad."""
        if month is None:
            month = datetime.now(ZoneInfo("Europe/Oslo")).strftime("%Y-%m")
        if not isinstance(month, str) or not re.fullmatch(r"\d{4}-\d{2}", month):
            raise ValueError("month må ha format YYYY-MM.")
        try:
            start = date.fromisoformat(f"{month}-01")
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        except (ValueError, OverflowError):
            raise ValueError("month må vere ein gyldig månad på format YYYY-MM.") from None
        return month, start, end

    @staticmethod
    def _pickup_abbreviation(name: str) -> str:
        """Typekoden i appens kalender, t.d. «Går hjem selv …» -> GHS."""
        words = [word for word in name.split(" ") if word.strip()]
        if len(words) <= 1:
            return name[:3].upper()
        return "".join(word[0] for word in words[:3]).upper()

    def pickup_notes(self, child_id: str, month: str | None = None,
                     day: str | None = None) -> dict:
        """Hentemeldingar for barnet i éin kalendermånad, som i appens månadsvising.

        day (YYYY-MM-DD) hentar månaden for dagen og held berre på meldingar med
        ein førekomst den dagen. Førekomstane er UTC-tidspunkt for midnatt i Oslo.
        """
        if day is not None:
            if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError("day må ha format YYYY-MM-DD.")
            try:
                selected = date.fromisoformat(day)
            except ValueError:
                raise ValueError("day må vere ein gyldig dato på format YYYY-MM-DD.") from None
            if month is not None and month != day[:7]:
                raise ValueError("month og day må gjelde same månad.")
            month = day[:7]
        month, start, end = self._month_range(month)
        units = self._after_school_units(child_id)
        result = {
            "childId": child_id, "month": month, "fromDate": start.isoformat(),
            "toDateExclusive": end.isoformat(),
            "afterSchoolUnits": [{"id": unit.get("id"), "name": unit.get("name")}
                                 for unit in units],
        }
        if not units:
            # Appen hentar ikkje hentemeldingar når barnet manglar SFO-eining.
            result.update(notes=[], note="Barnet har inga SFO-eining; ingen hentemeldingar.")
            return result
        data = self.get_json("/api/check-in-notes", params={
            "childPersonId": child_id, "fromDate": start.isoformat(), "toDate": end.isoformat(),
        })
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("Ugyldig svar frå Vigilo for hentemeldingar.")
        for note in items:
            note_type = note.get("type") if isinstance(note, dict) else None
            name = note_type.get("name") if isinstance(note_type, dict) else None
            if isinstance(name, str):
                note["typeAbbreviation"] = self._pickup_abbreviation(name)
        if day is not None:
            oslo = ZoneInfo("Europe/Oslo")
            def occurs(note):
                for value in note.get("dateOccurrences") or [] if isinstance(note, dict) else []:
                    try:
                        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                    except ValueError:
                        continue
                    if moment.tzinfo is not None and moment.astimezone(oslo).date() == selected:
                        return True
                return False
            result["day"] = day
            items = [note for note in items if occurs(note)]
            # Som appen: sist endra melding gjeld dagen; ved likt tidspunkt vinn den første.
            def updated(note):
                try:
                    return datetime.fromisoformat(str(note.get("lastUpdatedTime")).replace("Z", "+00:00"))
                except ValueError:
                    return None
            winner = None
            for note in items:
                moment = updated(note)
                if moment is not None and moment.tzinfo is not None and (
                        winner is None or updated(winner) < moment):
                    winner = note
            for note in items:
                note["active"] = note is winner
            if winner is not None:
                result["activeNoteId"] = winner.get("id")
        result["notes"] = items
        return result

    def _require_after_school_unit(self, child_id: str, organizational_unit_id: str) -> None:
        if not isinstance(organizational_unit_id, str) or not organizational_unit_id.strip():
            raise ValueError("organizational_unit_id må vere utfylt.")
        if not any(unit.get("id") == organizational_unit_id
                   for unit in self._after_school_units(child_id)):
            raise ValueError("organizational_unit_id må vere ei SFO-eining for barnet; "
                             "sjå afterSchoolUnits i list_pickup_notes.")

    def pickup_note_options(self, child_id: str, organizational_unit_id: str) -> dict:
        """Aktiverte kategoriar, meldingstypar og registreringsfristar for ei SFO-eining."""
        self._require_after_school_unit(child_id, organizational_unit_id)
        config = self.get_json("/api/check-in-note-configuration",
                               headers={"X-Organizational-Unit-Id": organizational_unit_id})
        categories = config.get("enabledCategories") if isinstance(config, dict) else None
        if not isinstance(categories, list) or not all(isinstance(c, str) for c in categories):
            raise ValueError("Ugyldig konfigurasjonssvar frå Vigilo for hentemeldingar.")
        # Appen hentar alle typar utan kategori og vel deretter konfigurasjon per kategori.
        types = self.get_json("/api/check-in-note-types")
        type_items = types.get("items") if isinstance(types, dict) else None
        if not isinstance(type_items, list):
            raise ValueError("Ugyldig svar frå Vigilo for typar hentemeldingar.")
        return {
            "childId": child_id, "organizationalUnitId": organizational_unit_id,
            "enabledCategories": categories,
            # Appens filtrering av typar er ikkje kartlagd; marker i staden kategorien.
            "types": [{**t, "categoryEnabled": t.get("category") in categories}
                      for t in type_items if isinstance(t, dict)],
            "registrationDeadlines": [
                self.get_json("/api/check-in-note-configuration/registration-deadlines", params={
                    "organizationalUnitId": organizational_unit_id, "noteCategory": category,
                }) for category in categories
            ],
        }

    PICKUP_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")

    @staticmethod
    def _pickup_earliest_date(deadline) -> date | None:
        """Tidlegaste dato som i appen: UTC til Oslo-tid, helg flytta til måndag.

        Manglar eller ugyldig verdi gir ingen lokal grense; serveren avgjer då.
        """
        value = deadline.get("earliestAllowedDate") if isinstance(deadline, dict) else None
        if not isinstance(value, str) or not value:
            return None
        try:
            moment = datetime.fromisoformat(value.replace("Z", "")[:19])
        except ValueError:
            return None
        local = moment.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Europe/Oslo")).date()
        return local + timedelta(days={5: 2, 6: 1}.get(local.weekday(), 0))

    @staticmethod
    def _pickup_dates(from_date: str, to_date: str) -> tuple[date, date]:
        if not all(isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)
                   for d in (from_date, to_date)):
            raise ValueError("Datoane må ha format YYYY-MM-DD.")
        try:
            start, end = date.fromisoformat(from_date), date.fromisoformat(to_date)
        except ValueError:
            raise ValueError("Datoane må vere gyldige datoar på format YYYY-MM-DD.") from None
        if end < start:
            raise ValueError("to_date kan ikkje vere før from_date.")
        if end == date.max:
            raise ValueError("to_date må tillate sluttdato dagen etter.")
        return start, end

    @staticmethod
    def _pickup_time(time_of_day: str) -> str:
        if not isinstance(time_of_day, str) or not re.fullmatch(r"\d{2}:\d{2}", time_of_day):
            raise ValueError("time_of_day må ha format HH:MM.")
        hour, minute = int(time_of_day[:2]), int(time_of_day[3:])
        # Appens timehjul: 06–18 i kvarter, 18:00 er siste val.
        if minute not in (0, 15, 30, 45) or not (6 <= hour < 18 or (hour, minute) == (18, 0)):
            raise ValueError("time_of_day må vere eit kvarter mellom 06:00 og 18:00.")
        return f"{time_of_day}:00"

    def _pickup_repeat(self, repeat_days, every_other_week) -> list[str] | None:
        if type(every_other_week) is not bool:
            raise ValueError("every_other_week må vere true eller false.")
        if repeat_days is None:
            if every_other_week:
                raise ValueError("every_other_week krev repeat_days.")
            return None
        if (not isinstance(repeat_days, list) or not repeat_days
                or any(d not in self.PICKUP_WEEKDAYS for d in repeat_days)):
            raise ValueError("repeat_days må vere minst éin av " + ", ".join(self.PICKUP_WEEKDAYS) + ".")
        return [d for d in self.PICKUP_WEEKDAYS if d in repeat_days]

    def _pickup_body(
        self, child_id: str, organizational_unit_id: str, type_id: str, start: date,
        end: date, wire_time: str, note_text: str | None, repeat_days: list[str] | None,
        every_other_week: bool, check_deadline: bool = True,
    ) -> tuple[dict, dict]:
        """Validér mot konfigurasjonen og bygg felles body for POST og PUT.

        Som appens CreateCheckoutNoteUseCase: kategori frå typen, eksklusiv toDate,
        og Gson utelèt daysOfWeek når det er null.
        """
        if not isinstance(type_id, str) or not type_id.strip():
            raise ValueError("type_id må vere utfylt.")
        if note_text is not None and not isinstance(note_text, str):
            raise ValueError("note_text må vere tekst eller null.")
        options = self.pickup_note_options(child_id, organizational_unit_id)
        selected = next((t for t in options["types"] if t.get("id") == type_id), None)
        if (selected is None or selected.get("isActive") is not True
                or selected.get("isDeleted") is True or not selected["categoryEnabled"]
                or not isinstance(selected.get("category"), str)):
            raise ValueError("Vel ein aktiv type med aktivert kategori frå pickup_note_options.")
        category = selected["category"]
        if selected.get("useComment") is True and not (note_text or "").strip():
            raise ValueError("Denne typen krev tekst i note_text.")
        if check_deadline:
            earliest = self._pickup_earliest(options, category)
            if earliest is not None and start < earliest:
                raise ValueError(f"Registreringsfristen er passert; tidlegaste dato er {earliest.isoformat()}.")
        recurrence = {"recurrenceType": "weekly" if repeat_days else "daily",
                      "interval": 2 if repeat_days and every_other_week else 1}
        if repeat_days:
            recurrence["daysOfWeek"] = repeat_days
        return {
            "category": category, "typeId": type_id,
            "fromDate": start.isoformat(), "toDate": (end + timedelta(days=1)).isoformat(),
            "recurrencePattern": recurrence, "timeOfDay": wire_time, "noteText": note_text or "",
        }, selected

    def _pickup_earliest(self, options: dict, category: str) -> date | None:
        deadline = next((d for d in options["registrationDeadlines"]
                         if isinstance(d, dict) and d.get("noteCategory") == category), None)
        return self._pickup_earliest_date(deadline)

    def _pickup_write(self, method: str, path: str, payload: dict | None,
                      organizational_unit_id: str, outcome: str) -> None:
        """Skriv med SFO-einingsheader; kjende valideringskodar blir forklarte."""
        try:
            self._write_json(method, path, payload, retry_401=True,
                             headers={"X-Organizational-Unit-Id": organizational_unit_id},
                             outcome=outcome)
        except httpx.HTTPStatusError as error:
            codes = self._validation_codes(error.response)
            if not codes:
                raise
            if "registration_deadline_has_passed_for_date" in codes:
                raise ValueError("Vigilo avviste: registreringsfristen er passert for datoen. "
                                 "Sjå registrationDeadlines i pickup_note_options.") from None
            raise ValueError("Vigilo avviste hentemeldinga: " + ", ".join(codes) + ".") from None

    def create_pickup_note(
        self, child_id: str, organizational_unit_id: str, type_id: str,
        from_date: str, to_date: str, time_of_day: str, note_text: str | None = None,
        repeat_days: list[str] | None = None, every_other_week: bool = False,
    ) -> dict:
        """Opprett éi hentemelding (POST /api/check-in-notes) som appen gjer det.

        Datoar YYYY-MM-DD med begge dagar inkludert; tid HH:MM i kvarter mellom
        06:00 og 18:00. Utan repeat_days gjeld meldinga kvar dag i perioden.
        """
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        if not isinstance(type_id, str) or not type_id.strip():
            raise ValueError("type_id må vere utfylt.")
        start, end = self._pickup_dates(from_date, to_date)
        wire_time = self._pickup_time(time_of_day)
        if note_text is not None and not isinstance(note_text, str):
            raise ValueError("note_text må vere tekst eller null.")
        repeat_days = self._pickup_repeat(repeat_days, every_other_week)
        body, selected = self._pickup_body(
            child_id, organizational_unit_id, type_id, start, end, wire_time, note_text,
            repeat_days, every_other_week)
        self._pickup_write("POST", "/api/check-in-notes", {"childPersonIds": [child_id], **body},
                           organizational_unit_id,
                           "Hentemeldinga kan vere oppretta. Kontroller list_pickup_notes")
        return {
            "status": "created", "childId": child_id,
            "organizationalUnitId": organizational_unit_id,
            "type": {"id": type_id, "name": selected.get("name"), "category": body["category"]},
            "fromDate": from_date, "toDate": to_date, "timeOfDay": time_of_day,
            "repeatDays": repeat_days, "everyOtherWeek": bool(repeat_days and every_other_week),
            "noteText": note_text or "",
            "verify": f"Kontroller med list_pickup_notes for {from_date[:7]}.",
        }

    def _existing_pickup_note(self, child_id: str, note_id: str, month: str) -> dict:
        """Finn meldinga i månadslista; appen har ingen GET for éi melding."""
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        if not isinstance(note_id, str) or not note_id.strip():
            raise ValueError("note_id må vere utfylt.")
        with self.fresh_reads(True):
            notes = self.pickup_notes(child_id, month)["notes"]
        note = next((n for n in notes if isinstance(n, dict) and n.get("id") == note_id), None)
        if note is None:
            raise ValueError("Fann ikkje hentemeldinga for barnet i månaden; "
                             "bruk id og ein månad frå list_pickup_notes.")
        if note.get("childPersonId") not in (None, child_id):
            raise ValueError("Hentemeldinga høyrer ikkje til barnet.")
        unit = note.get("organizationalUnitId")
        if not isinstance(unit, str) or not unit:
            raise ValueError("Hentemeldinga manglar SFO-eining i svaret frå Vigilo.")
        self._require_after_school_unit(child_id, unit)
        return note

    @staticmethod
    def _note_date(value) -> date:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            raise ValueError("Ugyldig dato i hentemeldinga frå Vigilo.") from None

    def update_pickup_note(
        self, child_id: str, note_id: str, month: str, type_id: str | None = None,
        from_date: str | None = None, to_date: str | None = None,
        time_of_day: str | None = None, note_text: str | None = None,
        repeat_days: list[str] | None = None, every_other_week: bool | None = None,
    ) -> dict:
        """Endre heile serien (PUT /api/check-in-notes/{id}) som appens endringsskjerm.

        Felt som er None beheld verdien frå meldinga. repeat_days=[] slår av
        gjentaking. Ein vekentleg serie utan dagar blir avvist: serveren lagrar han,
        men han gjeld då berre startdagen.
        """
        note = self._existing_pickup_note(child_id, note_id, month)
        if note.get("canUpdate") is not True:
            hint = (" Bruk set_pickup_note_end_date for ny sluttdato."
                    if note.get("canUpdateToDate") is True else "")
            raise ValueError("Vigilo tillèt ikkje å endre denne hentemeldinga (canUpdate=false)." + hint)
        unit = note["organizationalUnitId"]
        pattern = note.get("recurrencePattern") if isinstance(note.get("recurrencePattern"), dict) else {}
        old_type = note.get("type") if isinstance(note.get("type"), dict) else {}

        old_start = self._note_date(note.get("fromDate"))
        old_end = self._note_date(note.get("toDate")) - timedelta(days=1)
        start, end = self._pickup_dates(
            from_date if from_date is not None else old_start.isoformat(),
            to_date if to_date is not None else old_end.isoformat())
        if time_of_day is None:
            time_of_day = str(note.get("timeOfDay") or "")[:5]
        try:
            wire_time = self._pickup_time(time_of_day)
        except ValueError as error:
            raise ValueError(f"{error} Oppgi time_of_day.") from None
        if note_text is None:
            note_text = note.get("noteText") if isinstance(note.get("noteText"), str) else ""
        if type_id is None:
            type_id = old_type.get("id")

        if repeat_days == []:
            if every_other_week:
                raise ValueError("every_other_week krev repeat_days.")
            repeat_days, every_other_week = None, False
        elif repeat_days is None and pattern.get("recurrenceType") == "weekly":
            old_days = [d.lower() for d in pattern.get("daysOfWeek") or [] if isinstance(d, str)]
            if not old_days:
                raise ValueError("Serien er vekentleg utan vekedagar. Oppgi repeat_days, "
                                 "eller repeat_days=[] for å slå av gjentaking.")
            repeat_days = old_days
            if every_other_week is None:
                every_other_week = pattern.get("interval") == 2
        if every_other_week is None:
            every_other_week = False
        repeat_days = self._pickup_repeat(repeat_days, every_other_week)

        body, selected = self._pickup_body(
            child_id, unit, type_id, start, end, wire_time, note_text, repeat_days,
            every_other_week, check_deadline=start != old_start)
        self._pickup_write("PUT", f"/api/check-in-notes/{quote(note_id, safe='')}", body, unit,
                           "Hentemeldinga kan vere endra. Kontroller list_pickup_notes")
        return {
            "status": "updated", "childId": child_id, "noteId": note_id,
            "organizationalUnitId": unit,
            "type": {"id": type_id, "name": selected.get("name"), "category": body["category"]},
            "fromDate": start.isoformat(), "toDate": end.isoformat(), "timeOfDay": wire_time[:5],
            "repeatDays": repeat_days, "everyOtherWeek": bool(repeat_days and every_other_week),
            "noteText": body["noteText"],
            "verify": f"Kontroller med list_pickup_notes for {start.isoformat()[:7]}.",
        }

    def set_pickup_note_end_date(self, child_id: str, note_id: str, month: str,
                                 last_date: str) -> dict:
        """Ny siste dag for ein serie (PUT /api/check-in-notes/{id}/to-date).

        Vigilo lagrar toDate som eksklusiv slutt (live 2026-10-16), så siste dag
        blir sendt som dagen etter. Appen sender vald dag utan +1 og kortar
        dermed serien éin dag meir enn vald; det blir ikkje kopiert.
        """
        note = self._existing_pickup_note(child_id, note_id, month)
        if note.get("canUpdateToDate") is not True:
            raise ValueError("Vigilo tillèt ikkje ny sluttdato for denne hentemeldinga "
                             "(canUpdateToDate=false).")
        if not isinstance(last_date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", last_date):
            raise ValueError("last_date må ha format YYYY-MM-DD.")
        try:
            last = date.fromisoformat(last_date)
        except ValueError:
            raise ValueError("last_date må vere ein gyldig dato på format YYYY-MM-DD.") from None
        unit = note["organizationalUnitId"]
        start = self._note_date(note.get("fromDate"))
        if last < start:
            raise ValueError(f"last_date kan ikkje vere før startdatoen {start.isoformat()}.")
        # Som sluttdatoskjermen: frå fristen når han finst, elles frå i dag.
        category = note.get("category")
        earliest = (self._pickup_earliest(self.pickup_note_options(child_id, unit), category)
                    if isinstance(category, str) else None)
        if earliest is None:
            earliest = datetime.now(ZoneInfo("Europe/Oslo")).date()
        if last < earliest:
            raise ValueError(f"last_date kan ikkje vere før {earliest.isoformat()}.")
        self._pickup_write("PUT", f"/api/check-in-notes/{quote(note_id, safe='')}/to-date",
                           {"toDate": (last + timedelta(days=1)).isoformat()}, unit,
                           "Sluttdatoen kan vere endra. Kontroller list_pickup_notes")
        return {
            "status": "endDateUpdated", "childId": child_id, "noteId": note_id,
            "organizationalUnitId": unit, "lastDate": last.isoformat(),
            "verify": f"Kontroller med list_pickup_notes for {last.isoformat()[:7]}.",
        }

    def delete_pickup_note(self, child_id: str, note_id: str, month: str) -> dict:
        """Slett heile hentemeldinga/serien (DELETE /api/check-in-notes/{id})."""
        note = self._existing_pickup_note(child_id, note_id, month)
        if note.get("canDelete") is not True:
            raise ValueError("Vigilo tillèt ikkje å slette denne hentemeldinga (canDelete=false).")
        unit = note["organizationalUnitId"]
        self._pickup_write("DELETE", f"/api/check-in-notes/{quote(note_id, safe='')}", None, unit,
                           "Hentemeldinga kan vere sletta. Kontroller list_pickup_notes")
        return {
            "status": "deleted", "childId": child_id, "noteId": note_id,
            "organizationalUnitId": unit,
            "verify": f"Kontroller med list_pickup_notes for {month}.",
        }

    # --- Påmeldingsskjema (forms/registrations) ---------------------------
    # Kartlagt frå appens RegistrationDetailsViewModel og
    # MeetingsAndRegistrationsRepositoryImpl. inviteePersonId er userId frå
    # sesjonen, dvs. sub i access-tokenet.

    REGISTRATION_TYPES = ("singleChoice", "multipleChoices", "rankedChoices")

    def registration_forms(self, child_id: str) -> dict:
        """Påmeldingsskjema for barnet med val, frist og eventuelt svar."""
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        if not any(isinstance(c, dict) and c.get("childId") == child_id
                   for c in self.get_children()):
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        data = self.get_json(f"/api/forms/registrations/invitations/{quote(child_id, safe='')}")
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("Ugyldig svar frå Vigilo for påmeldingar.")
        now = datetime.now(ZoneInfo("UTC"))
        for item in items:
            if isinstance(item, dict):
                deadline = self._registration_deadline(item)
                # Som appen: svar kan givast og endrast fram til fristen.
                item["canReply"] = deadline is not None and deadline > now
        return {"childId": child_id, "registrations": [i for i in items if isinstance(i, dict)]}

    @staticmethod
    def _registration_deadline(item: dict) -> datetime | None:
        value = item.get("registrationDeadline")
        if not isinstance(value, str) or not value:
            return None
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo is not None else None

    def _open_registration(self, child_id: str, registration_id: str) -> dict:
        if not isinstance(registration_id, str) or not registration_id.strip():
            raise ValueError("registration_id må vere utfylt.")
        with self.fresh_reads(True):
            items = self.registration_forms(child_id)["registrations"]
        item = next((i for i in items if i.get("id") == registration_id), None)
        if item is None:
            raise ValueError("Fann ikkje påmeldinga for barnet; bruk id frå list_registrations.")
        if item["canReply"] is not True:
            raise ValueError("Fristen for påmeldinga er passert; svaret kan ikkje endrast.")
        return item

    def reply_registration(self, child_id: str, registration_id: str,
                           choice_ids: list[str]) -> dict:
        """Svar på eit påmeldingsskjema (POST …/replies) som appen gjer det.

        singleChoice: nøyaktig eitt val. multipleChoices: minst eitt val.
        rankedChoices: alle val i prioritert rekkjefølgje. Eit nytt svar
        erstattar det førre, som når appen lagrar på nytt.
        """
        item = self._open_registration(child_id, registration_id)
        kind = item.get("registrationType")
        if kind not in self.REGISTRATION_TYPES:
            raise ValueError("Ukjend type påmelding; svar i appen.")
        choices = {c.get("registrationChoiceId"): c for c in item.get("registrationChoices") or []
                   if isinstance(c, dict) and isinstance(c.get("registrationChoiceId"), str)}
        if (not isinstance(choice_ids, list) or not choice_ids
                or not all(isinstance(c, str) for c in choice_ids)):
            raise ValueError("choice_ids må vere ei liste med registrationChoiceId.")
        if len(set(choice_ids)) != len(choice_ids):
            raise ValueError("choice_ids kan ikkje innehalde same val fleire gonger.")
        if any(c not in choices for c in choice_ids):
            raise ValueError("Ukjend val; bruk registrationChoiceId frå list_registrations.")
        if kind == "singleChoice" and len(choice_ids) != 1:
            raise ValueError("Denne påmeldinga krev nøyaktig eitt val.")
        if kind == "rankedChoices" and set(choice_ids) != set(choices):
            raise ValueError("Denne påmeldinga krev alle val i prioritert rekkjefølgje.")
        # rank: choiceNumber for enkelt-/fleirval, plassering for prioriterte val.
        selected = []
        for position, choice_id in enumerate(choice_ids, start=1):
            rank = position if kind == "rankedChoices" else choices[choice_id].get("choiceNumber")
            if type(rank) is not int:
                raise ValueError("Ugyldig choiceNumber i påmeldinga frå Vigilo.")
            selected.append({"rank": rank, "registrationChoiceId": choice_id})
        self._write_json(
            "POST", f"/api/forms/registrations/{quote(registration_id, safe='')}/replies",
            {"childPersonId": child_id, "selectedRegistrationChoices": selected,
             "inviteePersonId": self.user_id},
            retry_401=True,
            outcome="Svaret kan vere registrert. Kontroller list_registrations")
        return {
            "status": "replied", "childId": child_id, "registrationId": registration_id,
            "title": item.get("title"), "replacedPreviousReply": item.get("reply") is not None,
            "selectedChoices": [{"registrationChoiceId": s["registrationChoiceId"], "rank": s["rank"],
                                 "choiceText": choices[s["registrationChoiceId"]].get("choiceText")}
                                for s in selected],
            "verify": "Kontroller reply med list_registrations.",
        }

    def withdraw_registration_reply(self, child_id: str, registration_id: str) -> dict:
        """Trekk tilbake svaret (DELETE …/replies/{userId}/{childId}) som appen."""
        item = self._open_registration(child_id, registration_id)
        if item.get("reply") is None:
            raise ValueError("Påmeldinga har ikkje noko svar å trekkje tilbake.")
        self._write_json(
            "DELETE",
            f"/api/forms/registrations/{quote(registration_id, safe='')}/replies/"
            f"{quote(self.user_id, safe='')}/{quote(child_id, safe='')}",
            None, retry_401=True,
            outcome="Svaret kan vere trekt tilbake. Kontroller list_registrations")
        return {
            "status": "withdrawn", "childId": child_id, "registrationId": registration_id,
            "title": item.get("title"),
            "verify": "Kontroller at reply er null med list_registrations.",
        }

    # --- Møteinvitasjonar (forms/meetings) --------------------------------
    # Appen (MeetingDetailsViewModel, RxRestAPIService.submitMeetingOccurrenceResponse):
    # éin POST per valt tidspunkt med {childPersonId, inviteePersonId=userId,
    # meetingOccurrenceId}; avmelding er DELETE …/replies/{userId}/{childId}.
    # Svar er ope når fristen manglar eller ikkje er passert, og berre ledige
    # tidspunkt (eller det alt valde) kan veljast.

    def meeting_invitations(self, child_id: str) -> dict:
        """Møteinvitasjonar for barnet med tidspunkt, frist og eventuelt svar."""
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        if not any(isinstance(c, dict) and c.get("childId") == child_id
                   for c in self.get_children()):
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        data = self.get_json(f"/api/forms/meetings/invitations/{quote(child_id, safe='')}")
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise ValueError("Ugyldig svar frå Vigilo for møteinvitasjonar.")
        now = datetime.now(ZoneInfo("UTC"))
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            deadline = self._registration_deadline(item)
            item["canReply"] = (item.get("registrationDeadline") in (None, "")
                                or (deadline is not None and deadline > now))
            out.append(item)
        return {"childId": child_id, "meetings": out}

    def _open_meeting(self, child_id: str, meeting_id: str) -> dict:
        if not isinstance(meeting_id, str) or not meeting_id.strip():
            raise ValueError("meeting_id må vere utfylt.")
        with self.fresh_reads(True):
            items = self.meeting_invitations(child_id)["meetings"]
        item = next((i for i in items if i.get("id") == meeting_id), None)
        if item is None:
            raise ValueError("Fann ikkje møteinvitasjonen for barnet; bruk id frå "
                             "list_meeting_invitations.")
        if item["canReply"] is not True:
            raise ValueError("Fristen for møtet er passert; svaret kan ikkje endrast.")
        return item

    @staticmethod
    def _meeting_reply_occurrence(item: dict) -> str | None:
        reply = item.get("reply")
        return reply.get("meetingOccurrenceId") if isinstance(reply, dict) else None

    def reply_meeting(self, child_id: str, meeting_id: str, occurrence_id: str) -> dict:
        """Vel eit tidspunkt i ein møteinvitasjon (POST …/replies) som appen."""
        item = self._open_meeting(child_id, meeting_id)
        if not isinstance(occurrence_id, str) or not occurrence_id.strip():
            raise ValueError("occurrence_id må vere utfylt.")
        occurrence = next((o for o in item.get("meetingOccurrences") or []
                           if isinstance(o, dict) and o.get("meetingOccurrenceId") == occurrence_id),
                          None)
        if occurrence is None:
            raise ValueError("Ukjent tidspunkt; bruk meetingOccurrenceId frå "
                             "list_meeting_invitations.")
        current = self._meeting_reply_occurrence(item)
        if current == occurrence_id:
            raise ValueError("Dette tidspunktet er alt valt.")
        if occurrence.get("isAvailable") is not True:
            raise ValueError("Tidspunktet er ikkje ledig lenger.")
        self._write_json(
            "POST", f"/api/forms/meetings/{quote(meeting_id, safe='')}/replies",
            {"childPersonId": child_id, "inviteePersonId": self.user_id,
             "meetingOccurrenceId": occurrence_id},
            retry_401=True,
            outcome="Svaret kan vere registrert. Kontroller list_meeting_invitations")
        return {
            "status": "replied", "childId": child_id, "meetingId": meeting_id,
            "title": item.get("title"), "meetingOccurrenceId": occurrence_id,
            "startTime": occurrence.get("startTime"), "endTime": occurrence.get("endTime"),
            "replacedPreviousReply": current is not None,
            "verify": "Kontroller reply med list_meeting_invitations.",
        }

    def withdraw_meeting_reply(self, child_id: str, meeting_id: str) -> dict:
        """Meld av eit valt møtetidspunkt (DELETE …/replies/{userId}/{childId}) som appen."""
        item = self._open_meeting(child_id, meeting_id)
        if self._meeting_reply_occurrence(item) is None:
            raise ValueError("Møtet har ikkje noko svar å trekkje tilbake.")
        self._write_json(
            "DELETE",
            f"/api/forms/meetings/{quote(meeting_id, safe='')}/replies/"
            f"{quote(self.user_id, safe='')}/{quote(child_id, safe='')}",
            None, retry_401=True,
            outcome="Svaret kan vere trekt tilbake. Kontroller list_meeting_invitations")
        return {
            "status": "withdrawn", "childId": child_id, "meetingId": meeting_id,
            "title": item.get("title"),
            "verify": "Kontroller at reply er null med list_meeting_invitations.",
        }

    @staticmethod
    def _validation_codes(response: httpx.Response) -> list[str]:
        """Kodane i Vigilos ValidationError-svar (type og validationErrors[*].errorCode)."""
        try:
            body = response.json()
        except ValueError:
            return []
        if not isinstance(body, dict):
            return []
        codes = [body["type"]] if isinstance(body.get("type"), str) else []
        details = body.get("validationErrors")
        if isinstance(details, dict):
            codes += [d["errorCode"] for d in details.values()
                      if isinstance(d, dict) and isinstance(d.get("errorCode"), str)]
        return [c for c in codes if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", c)]

    # --- Web-foreldreportal ---------------------------------------------
    # Endepunkter kartlagt fra web-portalen (web-parent.prod.vigilo-oas.no),
    # 2026-09-12. Dekker det app-gatewayen mangler: timeplan, fravær,
    # samtykke, vurdering, nyheter. Alle bruker childId (=personId) og de
    # fleste også organizationalUnitId (skole/klasse) — begge kommer fra
    # web_children(). `week` er ISO-format "YYYY-WW" (se iso_week()).

    def web_children(self) -> list:
        """Barn fra web-portalen (rå). Hvert barn har `id` + `organizationalUnits`."""
        data = self.web_get_json("/api/children/my")
        return data if isinstance(data, list) else data.get("items", data.get("children", []))

    def children(self) -> list:
        """Én rad per barn/enhet, inkludert SFO, med stabile ID-er og type.

        Rå enhetsfelt og alle grupper beholdes. Barn uten enhet beholdes også.
        """
        out = []
        for c in self.web_children():
            for unit in c.get("organizationalUnits") or [{}]:
                groups = unit.get("groups") or []
                out.append({
                    "childId": c.get("id") or c.get("childId"),
                    "firstName": c.get("firstName"), "lastName": c.get("lastName"),
                    "organizationalUnitId": unit.get("id"),
                    "organizationalUnitType": unit.get("type"),
                    "organizationalUnit": dict(unit),
                    "school": unit.get("name"),
                    "group": groups[0].get("name") if groups else None,
                    "groups": groups,
                })
        return out

    def web_current_user(self) -> dict:
        return self.web_get_json("/api/current-user")

    NEWS_CHECK_TYPES = ("checkIn", "checkOut")

    def news_feed(self, child_id: str, before_date: str | None = None, page_size: int = 50,
                  include_check_ins: bool = False) -> dict:
        """«Siste nytt» som i appen (NewsFeedRemoteMediator): éi side bakover i tid.

        lastDate er eksklusiv dag; Vigilo gir heile dagar til minst minPageSize
        element (live 2026-10-31), og inn-/utsjekk tel med. Neste side: lastDate
        = dagen til det eldste elementet, slik appen blar.
        """
        if not isinstance(child_id, str) or not child_id.strip():
            raise ValueError("child_id må vere utfylt.")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 50:
            raise ValueError("page_size må vere 1–50.")
        oslo = ZoneInfo("Europe/Oslo")
        if before_date:
            try:
                last = date.fromisoformat(before_date)
            except (TypeError, ValueError):
                raise ValueError("before_date må vere YYYY-MM-DD.") from None
        else:
            last = datetime.now(oslo).date() + timedelta(days=1)
        if not any(isinstance(c, dict) and c.get("childId") == child_id
                   for c in self.get_children()):
            raise ValueError("Fann ikkje barnet; bruk childId frå list_children.")
        data = self.get_json("/api/news-feed", params={
            "childId": child_id, "lastDate": last.isoformat(), "minPageSize": page_size})
        if not isinstance(data, list):
            raise ValueError("Ugyldig svar frå Vigilo for nyheiter.")
        items = [i for i in data if isinstance(i, dict)]
        oldest = None
        for item in items:
            try:
                posted = datetime.fromisoformat(str(item.get("postedTime")).replace("Z", "+00:00"))
            except ValueError:
                continue
            day = posted.astimezone(oslo).date() if posted.tzinfo else posted.date()
            oldest = day if oldest is None or day < oldest else oldest
        kept = [i for i in items if include_check_ins or i.get("type") not in self.NEWS_CHECK_TYPES]
        return {
            "childId": child_id,
            "beforeDate": last.isoformat(),
            "items": kept,
            "skippedCheckIns": len(items) - len(kept),
            # Færre enn bede om: Vigilo har ikkje eldre element.
            "nextBeforeDate": oldest.isoformat() if oldest and len(items) >= page_size else None,
        }

    def web_message_threads(
        self, child_id: str, from_date: str | None = None, to_date: str | None = None
    ) -> list:
        """Beskjedtråder via web-portalen (parallell til app-ens get_message_threads)."""
        from_date = from_date or (date.today() - timedelta(days=30)).isoformat()
        to_date = to_date or (date.today() + timedelta(days=1)).isoformat()
        return self.web_get_json(
            "/api/message-threads",
            params={
                "childIds": child_id,
                "fromDate": from_date,
                "toDate": to_date,
                "includeAfterSchoolMessages": "false",
            },
        )

    def absences(self, child_id: str, include_after_school: bool = False) -> list:
        """Fravær for et barn."""
        return self.web_get_json(
            "/api/absences",
            params={
                "childIds": child_id,
                "includeAfterSchoolAbsences": str(include_after_school).lower(),
            },
        )

    def consent_forms(self, child_id: str, organizational_unit_id: str) -> list:
        """Samtykkeskjemaer for et barn."""
        return self.web_get_json(
            "/api/consent-forms",
            params={"childId": child_id, "organizationalUnitId": organizational_unit_id},
        )

    def lessons(self, child_id: str, organizational_unit_id: str, week: str | None = None) -> list:
        """Timeplan/ukesplan for en gitt ISO-uke (default inneværende uke)."""
        return self.web_get_json(
            f"/api/students/{child_id}/lessons",
            params={"organizationalUnitId": organizational_unit_id, "week": week or iso_week()},
        )

    def scheduling_events(
        self, child_id: str, organizational_unit_id: str, week: str | None = None
    ) -> list:
        """Timeplan-hendelser (prøver, aktiviteter o.l.) for en ISO-uke."""
        return self.web_get_json(
            f"/api/scheduling-events/{child_id}/student",
            params={"organizationalUnitId": organizational_unit_id, "week": week or iso_week()},
        )

    def school_years(self, organizational_unit_id: str) -> list:
        """Skoleår for en enhet — trengs bl.a. for å hente vurderinger per termin."""
        return self.web_get_json(
            "/api/school-years", params={"organizationalUnitId": organizational_unit_id}
        )

    # TODO(kartlegging): selve karakter-/vurderings-endepunktet laster først
    # etter valg av skoleår/termin i Vurdering-fanen — sniff det med web_api_get.

    # --- Vedlegg (f.eks. ukeplan-PDF i en melding) ----------------------
    # Meldinger fra app-gatewayen (get_thread) har vedlegg med en ferdig-signert
    # blob-URL (Azure SAS, gyldig ~6 t) — kan lastes ned direkte uten auth.
    # Hent tråden fersk rett før nedlasting, ellers kan URL-en være utløpt.

    def read_thread_attachments(self, thread_uid: str, max_chars: int = 40000) -> list:
        """Last ned og les vedleggene i en meldingstråd.

        Returnerer én post per vedlegg: {name, mimeType, text} for PDF/tekst, og
        {name, mimeType, note, url} for binærformater vi ikke leser. Brukes bl.a.
        til å lese ukeplan-PDF-er lagt ved i foreldremeldinger.
        """
        thread = self.get_thread(thread_uid)
        out = []
        for msg in thread.get("messages", []):
            for att in msg.get("attachments", []):
                name = att.get("name")
                mime = att.get("mimeType", "")
                url = att.get("url")
                if not url:
                    out.append({"name": name, "mimeType": mime, "note": "mangler URL"})
                    continue
                try:
                    resp = logged_get(url, origin="attachment", timeout=60, follow_redirects=True)
                    resp.raise_for_status()
                    text = _attachment_to_text(resp.content, mime, name)
                    if text is None:
                        out.append(
                            {
                                "name": name,
                                "mimeType": mime,
                                "note": "ikke-tekstlig format — ikke lest",
                                "url": url,
                            }
                        )
                    else:
                        out.append({"name": name, "mimeType": mime, "text": text[:max_chars]})
                except Exception as e:  # noqa: BLE001 — surface, ikke krasj
                    out.append(
                        {"name": name, "mimeType": mime, "note": f"nedlasting/lesing feilet: {e}"}
                    )
        return out

    def read_post_attachments(self, post_id: str, max_chars: int = 40000,
                              item_type: str = "") -> list:
        """Last ned og les vedleggene i eit element frå news_feed.

        Ukeplanen legges typisk ut her som en fler-ukers PDF (f.eks. «uke 36-38»),
        ikke som en meldingstråd. `post_id` er `id`-feltet fra `news_feed`.
        Oppslag (`post`) hentes fra web-API-et med auth. Pedagogiske planar
        (`pedagogicalPlan`, t.d. månadsplan i barnehagen) finst ikkje der:
        /api/posts/<id> gir då 404/502, så vi fell tilbake til plan-endepunktet.
        """
        if item_type == "pedagogicalPlan":
            return self.read_pedagogical_plan_attachments(post_id, max_chars)
        try:
            post = self.web_get_json(f"/api/posts/{quote(post_id, safe='')}")
        except httpx.HTTPStatusError as post_error:
            if item_type or post_error.response.status_code not in {400, 404, 502}:
                raise
            try:
                return self.read_pedagogical_plan_attachments(post_id, max_chars)
            except httpx.HTTPStatusError:
                raise post_error from None

        def download(att: dict) -> httpx.Response:
            return self.web_get(f"/api/posts/{quote(post_id, safe='')}/attachments/"
                                f"{quote(str(att['id']), safe='')}")

        return self._read_attachments(post.get("attachments", []), download, max_chars)

    def read_pedagogical_plan_attachments(self, plan_id: str, max_chars: int = 40000) -> list:
        """Les vedlegga til ein pedagogisk plan (news_feed-type `pedagogicalPlan`).

        Som Android-appen (GetPedagogicalPlanAttachmentUseCase → downloadFile):
        planen kjem frå app-gatewayen, og kvart vedlegg blir lasta ned frå si
        eiga `url`. Relative og gateway-URL-ar får app-auth, filestorage-URL-ar
        ingen auth (som AuthInterceptor). Andre vertar blir henta utan auth,
        slik at app-tokenet aldri går til ein ukjend vert.
        """
        plan = self.get_json(f"/api/pedagogical-plans/{quote(plan_id, safe='')}")
        if not isinstance(plan, dict):
            raise ValueError("Ugyldig svar frå Vigilo for pedagogisk plan.")
        gateway = httpx.URL(API_BASE).host

        def download(att: dict) -> httpx.Response:
            url = httpx.URL(att["url"])
            if not url.is_absolute_url or url.host == gateway or is_filestorage(url):
                return self.get(str(url))
            return logged_get(str(url), origin="attachment", timeout=60, follow_redirects=True)

        return self._read_attachments(plan.get("attachments", []), download, max_chars,
                                      key="url")

    @staticmethod
    def _read_attachments(attachments, download, max_chars: int, key: str = "id") -> list:
        out = []
        for att in attachments if isinstance(attachments, list) else []:
            if not isinstance(att, dict):
                continue
            name = att.get("name")
            mime = att.get("mimeType", "")
            if not att.get(key):
                out.append({"name": name, "mimeType": mime, "note": f"mangler {key}"})
                continue
            try:
                r = download(att)
                r.raise_for_status()
                text = _attachment_to_text(r.content, mime, name)
                if text is None:
                    out.append(
                        {"name": name, "mimeType": mime, "note": "ikke-tekstlig format — ikke lest"}
                    )
                else:
                    out.append({"name": name, "mimeType": mime, "text": text[:max_chars]})
            except Exception as e:  # noqa: BLE001 — surface, ikke krasj
                out.append(
                    {"name": name, "mimeType": mime, "note": f"nedlasting/lesing feilet: {e}"}
                )
        return out

    def close(self) -> None:
        self._read_cache.close()
        self._http.close()
        self._web.close()
