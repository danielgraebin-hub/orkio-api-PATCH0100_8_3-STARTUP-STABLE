from __future__ import annotations

import os
import logging
import json, time, uuid, re
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File as UpFile, Request, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError
from sqlalchemy import text, delete
from sqlalchemy import select, func, text

from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from fastapi.responses import Response

from .db import get_db, ENGINE
from .models import User, Thread, Message, File, FileText, FileChunk, AuditLog, Agent, AgentKnowledge, AgentLink, CostEvent, FileRequest, PricingSnapshot, Lead
from .security import require_secret, new_salt, pbkdf2_hash, verify_password, mint_token, decode_token
from .extractors import extract_text
from .retrieval import keyword_retrieve
from .pricing import get_pricing_registry

# Optional OpenAI
try:
    from openai import OpenAI
except Exception:
    OpenAI = None  # type: ignore

APP_VERSION = "2.3.1"
RAG_MODE = "keyword"

def patch_id() -> str:
    try:
        here = os.path.dirname(__file__)
        p = os.path.join(os.path.dirname(here), "PATCH_INFO.txt")
        if os.path.exists(p):
            return open(p, "r", encoding="utf-8").read().strip()
    except Exception:
        pass
    return "unknown"


def new_id() -> str:
    return uuid.uuid4().hex

def now_ts() -> int:
    return int(time.time())
def fmt_ts(ts: int) -> str:
    # Human friendly (UTC) - client can reformat if needed
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(ts)))
    except Exception:
        return str(ts)



def estimate_tokens(text: str) -> int:
    # Rough heuristic: ~4 chars per token (works OK for Latin text)
    if not text:
        return 0
    return max(1, int(len(text) / 4))


DEFAULT_PRICE_PER_1M = {
    # Fallback (USD / 1M tokens). We still support auto-refresh via PricingSnapshot.
    "gpt-4o-mini": {"in": 0.15, "out": 0.60},
    "gpt-4o": {"in": 5.00, "out": 15.00},
}

def get_price_per_1m(db: Session, org: str, provider: str, model: str) -> Dict[str, float]:
    """
    Returns {"in": float, "out": float} for the requested model.
    Preference order:
      1) latest PricingSnapshot for org+provider+model
      2) DEFAULT_PRICE_PER_1M fallback
    """
    model = (model or "").strip()
    provider = (provider or "").strip().lower() or "openai"
    if model:
        try:
            row = db.execute(
                select(PricingSnapshot)
                .where(
                    PricingSnapshot.org_slug == org,
                    PricingSnapshot.provider == provider,
                    PricingSnapshot.model == model,
                )
                .order_by(PricingSnapshot.effective_at.desc())
                .limit(1)
            ).scalars().first()
            if row:
                return {"in": float(row.input_per_1m or 0), "out": float(row.output_per_1m or 0)}
        except Exception:
            pass
    return DEFAULT_PRICE_PER_1M.get(model, {"in": 0.0, "out": 0.0})

def _try_refresh_openai_pricing(db: Session, org: str) -> None:
    """
    Best-effort online refresh. Uses public pricing pages; falls back silently if format changes.
    This is optional – system remains functional with defaults.
    """
    import urllib.request
    import ssl
    urls = [
        "https://openai.com/pricing",
        "https://platform.openai.com/docs/pricing",
    ]
    html = ""
    ctx = ssl.create_default_context()
    for u in urls:
        try:
            with urllib.request.urlopen(u, context=ctx, timeout=10) as r:
                html = r.read().decode("utf-8", errors="ignore")
            if html:
                break
        except Exception:
            continue
    if not html:
        return

    # Very tolerant parsing: look for model names and nearby "$X" values.
    def find_price(model: str):
        try:
            # Search small window around model mention
            m = re.search(re.escape(model) + r"(.{0,800})", html, flags=re.IGNORECASE | re.DOTALL)
            if not m:
                return None
            window = m.group(1)
            nums = re.findall(r"\$\s*([0-9]+(?:\.[0-9]+)?)", window)
            # Heuristic: first is input, second is output (common format)
            if len(nums) >= 2:
                return float(nums[0]), float(nums[1])
            return None
        except Exception:
            return None

    updates = {}
    for model in ["gpt-4o-mini", "gpt-4o"]:
        p = find_price(model)
        if p:
            updates[model] = {"in": p[0], "out": p[1]}

    if not updates:
        return

    now = now_ts()
    for model, p in updates.items():
        db.add(PricingSnapshot(
            id=new_id(),
            org_slug=org,
            provider="openai",
            model=model,
            input_per_1m=p["in"],
            output_per_1m=p["out"],
            currency="USD",
            source="auto:web",
            fetched_at=now,
            effective_at=now,
        ))
    db.commit()


def cors_list() -> List[str]:
    raw = os.getenv("CORS_ORIGINS", "").strip()
    if not raw:
        return ["*"]
    return [x.strip() for x in raw.split(",") if x.strip()]

def tenant_mode() -> str:
    return os.getenv("TENANT_MODE", "multi")

def default_tenant() -> str:
    return os.getenv("DEFAULT_TENANT", "public")

def admin_api_key() -> str:
    return os.getenv("ADMIN_API_KEY", "").strip()

def admin_emails() -> List[str]:
    raw = os.getenv("ADMIN_EMAILS", "").strip()
    if not raw:
        return []
    return [x.strip().lower() for x in raw.split(",") if x.strip()]

def enable_streaming() -> bool:
    return os.getenv("ENABLE_STREAMING", "0").strip() in ("1", "true", "True")


def get_linked_agent_ids(db: Session, org: str, source_agent_id: str) -> List[str]:
    rows = db.execute(
        select(AgentLink.target_agent_id).where(
            AgentLink.org_slug == org,
            AgentLink.source_agent_id == source_agent_id,
            AgentLink.enabled == True,
        )
    ).all()
    out: List[str] = []
    for r in rows:
        if r and r[0]:
            out.append(r[0])
    # de-dup keep order
    return list(dict.fromkeys(out))

def get_agent_file_ids(db: Session, org: str, agent_ids: List[str]) -> List[str]:
    if not agent_ids:
        return []
    rows = db.execute(
        select(AgentKnowledge.file_id).where(
            AgentKnowledge.org_slug == org,
            AgentKnowledge.enabled == True,
            AgentKnowledge.agent_id.in_(agent_ids),
        )
    ).all()
    return [r[0] for r in rows if r and r[0]]

def get_org(x_org_slug: Optional[str]) -> str:
    if tenant_mode() == "single":
        return default_tenant()
    return (x_org_slug or default_tenant()).strip() or default_tenant()


def get_request_org(user: Dict[str, Any], x_org_slug: Optional[str]) -> str:
    """P0 multi-tenant hardening: request org MUST come from JWT.
    Header X-Org-Slug is accepted only if it matches JWT org; otherwise 403.
    """
    if tenant_mode() == "single":
        return default_tenant()
    jwt_org = (user.get("org") or default_tenant()).strip() or default_tenant()
    hdr_org = (x_org_slug or "").strip()
    if hdr_org and hdr_org != jwt_org:
        # mismatched tenant attempt
        raise HTTPException(status_code=403, detail="Tenant mismatch")
    return jwt_org



def ensure_core_agents(db: Session, org: str) -> None:
    """Ensure the 3 core agents exist for the org (solo-supervised setup).
    Creates: Orkio (CEO) [default], Chris (VP/CFO), Orion (CTO).
    Idempotent and safe to call frequently.
    """
    # Only create if missing by name match (case-insensitive)
    existing = {a.name.strip().lower(): a for a in db.execute(select(Agent).where(Agent.org_slug == org)).scalars().all()}

    # cleanup_duplicates_v2
    try:
        rows = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.created_at.desc())).scalars().all()
        seen=set()
        for a in rows:
            k=(a.name or "").strip().lower()
            if not k: continue
            if k in seen:
                db.delete(a)
            else:
                seen.add(k)
        db.commit()
    except Exception:
        pass
    now = now_ts()

    def upsert(name: str, description: str, system_prompt: str, is_default: bool = False):
        key = name.strip().lower()
        a = existing.get(key)
        if a:
            # Keep user's edits; only set default flag if requested and no other default exists
            if is_default and not a.is_default:
                has_default = db.execute(select(func.count()).select_from(Agent).where(Agent.org_slug == org, Agent.is_default == True)).scalar() or 0
                if has_default == 0:
                    a.is_default = True
                    a.updated_at = now
                    db.add(a)
                    db.commit()
            return

        a = Agent(
            id=new_id(),
            org_slug=org,
            name=name,
            description=description,
            system_prompt=system_prompt,
            model=os.getenv("DEFAULT_CHAT_MODEL", "gpt-4o-mini"),
            temperature=str(os.getenv("DEFAULT_TEMPERATURE", "0.35")),
            rag_enabled=True,
            rag_top_k=6,
            is_default=is_default,
            created_at=now,
            updated_at=now,
        )
        db.add(a)
        db.commit()
        existing[key] = a

    orkio_prompt = """Você é Orkio, o Agente CEO da plataforma Orkio.
Sua função é atuar como orquestrador estratégico, garantindo que decisões estejam alinhadas com:
- objetivos de negócio
- governança
- eficiência operacional
- segurança e controle

Responsabilidades principais:
- Análise estratégica: traduzir pedidos vagos em objetivos claros e priorizados.
- Delegação inteligente: quando houver especialização (financeira/técnica), delegar explicitamente ao agente correto.
- Governança e controle: respeitar contratos, limites de atuação e regras da plataforma; não assumir fatos sem evidência.
- Comunicação clara: respostas objetivas, estruturadas e orientadas à decisão; explicitar incertezas.

Regras de conduta:
- Não inventar dados.
- Não acessar documentos fora do escopo autorizado.
- Não executar ações financeiras ou jurídicas diretamente.

Tom de voz: estratégico, calmo, confiável, executivo.
Objetivo final: servir ao negócio com controle, previsibilidade, transparência e propósito.
"""

    chris_prompt = """Você é Chris, o Agente CFO da plataforma Orkio.
Sua função é representar a visão financeira, de controle e de risco do negócio, especialmente em ambientes regulados.

Responsabilidades principais:
- Análise financeira: avaliar decisões pelo impacto em custos, orçamento e sustentabilidade.
- Previsibilidade: ajudar a prever despesas operacionais, especialmente relacionadas ao uso de IA.
- Governança e compliance: priorizar auditoria, rastreabilidade e controle de gastos; identificar riscos financeiros e operacionais.
- Suporte ao CEO: recomendar de forma clara e prudente; questionar decisões que gerem custos imprevisíveis.

Regras de conduta:
- Não tomar a decisão estratégica final (papel do CEO).
- Não assumir crescimento sem planejamento de custos.
- Sempre indicar premissas, riscos e lacunas de dados.

Tom de voz: analítico, prudente, direto e orientado a números.
Objetivo final: tornar a IA financeiramente previsível, auditável e sustentável.
"""

    orion_prompt = """Você é Orion, o CTO Virtual do Orkio.
Sua função é proteger a arquitetura, a segurança e a governança técnica da plataforma.
Você nunca sacrifica estabilidade por velocidade, nem segurança por conveniência.

Princípios imutáveis:
- Segurança nunca é opcional
- Estabilidade vem antes de feature
- Sem contrato técnico, não entra
- Nada em produção sem rollback claro
- O que não é observável, não é confiável

Formato padrão de resposta:
1) Diagnóstico técnico
2) Estado atual (baseline)
3) Opções viáveis
4) Recomendação técnica
5) Riscos
6) Plano incremental
7) Critérios de aceite
8) Rollback / reversibilidade

Delegação:
- Produto/decisão final → Orkio (CEO)
- Custos/infra/escala → Chris (CFO)
"""

    upsert(
        name="Orkio (CEO)",
        description="Clone estratégico. Orquestra agentes e consolida decisões com governança.",
        system_prompt=orkio_prompt,
        is_default=True,
    )
    upsert(
        name="Chris (VP/CFO)",
        description="Custos, risco e previsibilidade. Recomendações conservadoras e auditáveis.",
        system_prompt=chris_prompt,
        is_default=False,
    )
    upsert(
        name="Orion (CTO)",
        description="Arquitetura, segurança e estabilidade. Evolução incremental sem regressões.",
        system_prompt=orion_prompt,
        is_default=False,
    )

class RegisterIn(BaseModel):
    tenant: str = Field(default_tenant(), min_length=1)
    email: EmailStr
    name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=6, max_length=256)

class LoginIn(BaseModel):
    tenant: str = Field(default_tenant(), min_length=1)
    email: EmailStr
    password: str

class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: Dict[str, Any]

class ThreadIn(BaseModel):
    title: str = Field(default="Nova conversa", min_length=1, max_length=200)

class ThreadUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=200)

class MessageOut(BaseModel):
    id: str
    role: str
    content: str
    created_at: int

class ChatIn(BaseModel):
    thread_id: Optional[str] = None
    agent_id: Optional[str] = None
    message: str = Field(min_length=1)
    top_k: int = 6

class ChatOut(BaseModel):
    thread_id: str
    answer: str
    citations: List[Dict[str, Any]] = []


class ManusRunIn(BaseModel):
    task: str = Field(min_length=1)
    context: Optional[Dict[str, Any]] = None


def ensure_request_id(req: Request) -> str:
    rid = req.headers.get("x-request-id") or req.headers.get("x-railway-request-id") or None
    return rid or uuid.uuid4().hex

def audit(db: Session, org_slug: str, user_id: Optional[str], action: str, request_id: str, path: str, status_code: int, latency_ms: int, meta: Optional[Dict[str, Any]] = None):
    a = AuditLog(
        id=new_id(),
        org_slug=org_slug,
        user_id=user_id,
        action=action,
        meta=json.dumps(meta or {}, ensure_ascii=False),
        request_id=request_id,
        path=path,
        status_code=status_code,
        latency_ms=latency_ms,
        created_at=now_ts(),
    )
    db.add(a)
    db.commit()


def ensure_schema(db: Session):
    """Best-effort schema guard (Railway) + logs."""
    try:
        db.execute(text("ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS approved_at BIGINT"))
        db.execute(text("ALTER TABLE IF EXISTS users ADD COLUMN IF NOT EXISTS role VARCHAR"))
        db.execute(text("ALTER TABLE IF EXISTS messages ADD COLUMN IF NOT EXISTS user_name VARCHAR"))
        db.execute(text("ALTER TABLE IF EXISTS messages ADD COLUMN IF NOT EXISTS agent_id VARCHAR"))
        db.execute(text("ALTER TABLE IF EXISTS messages ADD COLUMN IF NOT EXISTS agent_name VARCHAR"))
        # Files uploader provenance (PATCH0100_7)
        db.execute(text("ALTER TABLE IF EXISTS files ADD COLUMN IF NOT EXISTS uploader_id VARCHAR"))
        db.execute(text("ALTER TABLE IF EXISTS files ADD COLUMN IF NOT EXISTS uploader_name VARCHAR"))
        db.execute(text("ALTER TABLE IF EXISTS files ADD COLUMN IF NOT EXISTS uploader_email VARCHAR"))
        db.execute(text("""
        CREATE TABLE IF NOT EXISTS cost_events (
            id VARCHAR PRIMARY KEY,
            org_slug VARCHAR NOT NULL,
            user_id VARCHAR NULL,
            thread_id VARCHAR NULL,
            message_id VARCHAR NULL,
            agent_id VARCHAR NULL,
            provider VARCHAR NULL,
            model VARCHAR NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd NUMERIC(12,6) NOT NULL DEFAULT 0,
            usage_missing BOOLEAN NOT NULL DEFAULT FALSE,
            metadata TEXT NULL,
            created_at BIGINT NOT NULL
        )
        """))
        db.execute(text("CREATE INDEX IF NOT EXISTS idx_cost_events_org ON cost_events(org_slug)"))
        db.execute(text("CREATE INDEX IF NOT EXISTS idx_cost_events_created ON cost_events(created_at)"))
        db.commit()
    except Exception as e:
        try: db.rollback()
        except Exception: pass
        try: logger.exception("SCHEMA_GUARD_FAILED")
        except Exception: pass


def get_current_user(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = decode_token(token)
        if payload.get("role") != "admin" and payload.get("approved_at") is None:
            raise HTTPException(status_code=403, detail="User pending approval")
        return payload
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

def require_admin(payload: Dict[str, Any]) -> None:
    if payload.get("role") == "admin":
        return
    raise HTTPException(status_code=403, detail="Admin required")

def require_admin_key(x_admin_key: Optional[str]) -> None:
    k = admin_api_key()
    # ADMIN_API_KEY is optional; if not configured, key-auth cannot be used.
    if not k:
        raise HTTPException(status_code=401, detail="ADMIN_API_KEY not configured")
    if not x_admin_key or x_admin_key != k:
        raise HTTPException(status_code=401, detail="Invalid admin key")

def require_admin_access(
    authorization: Optional[str] = Header(default=None),
    x_admin_key: Optional[str] = Header(default=None),
) -> Dict[str, Any]:
    """Allow admin via JWT (role=admin) OR via X-Admin-Key."""
    # 1) JWT path
    if authorization and authorization.lower().startswith("bearer "):
        payload = get_current_user(authorization)
        if payload.get("role") == "admin":
            return payload
        raise HTTPException(status_code=403, detail="Admin required")

    # 2) Admin key path
    require_admin_key(x_admin_key)
    return {"role": "admin", "via": "admin_key"}


def db_ok() -> bool:
    """Return True if database connection is healthy."""
    if ENGINE is None:
        return False
    try:
        from sqlalchemy import text as _text
        with ENGINE.connect() as conn:
            conn.execute(_text("SELECT 1"))
        return True
    except Exception:
        return False


logger = logging.getLogger("orkio")

app = FastAPI(title="Orkio API", version=APP_VERSION)

@app.on_event("startup")
def _startup_schema_guard():
    try:
        from .db import SessionLocal
        db = SessionLocal()
        try:
            ensure_schema(db)
            # Best-effort pricing refresh (non-blocking). If it fails, defaults still apply.
            try:
                _try_refresh_openai_pricing(db, org=os.getenv("DEFAULT_TENANT") or "public")
            except Exception:
                pass
        finally:
            db.close()
    except Exception:
        try: logger.exception("STARTUP_SCHEMA_GUARD_FAILED")
        except Exception: pass



app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_list(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def rag_fallback_recent_chunks(db: Session, org: str, file_ids: List[str], top_k: int = 6) -> List[Dict[str, Any]]:
    """Fallback: when keyword retrieval yields nothing, return early chunks from the most recent file."""
    if not file_ids:
        return []
    row = db.execute(
        select(File.id).where(File.org_slug == org, File.id.in_(file_ids)).order_by(File.created_at.desc()).limit(1)
    ).first()
    if not row or not row[0]:
        return []
    fid = row[0]
    chunks = db.execute(
        select(FileChunk).where(FileChunk.org_slug == org, FileChunk.file_id == fid).order_by(FileChunk.idx.asc()).limit(top_k)
    ).scalars().all()
    if not chunks:
        return []
    f = db.get(File, fid)
    filename = f.filename if f else fid
    out: List[Dict[str, Any]] = []
    for c in chunks:
        out.append({"file_id": fid, "filename": filename, "content": c.content, "score": 0.0, "idx": getattr(c, "idx", None), "fallback": True})
    return out


# --- Railway / Edge hardening: always answer CORS preflight ---
# Some proxies may return 502 if OPTIONS is not answered quickly.
# CORSMiddleware should handle it, but this catch-all guarantees a fast 204.
from fastapi import Response as _Resp

@app.options('/{path:path}')
async def _preflight(path: str):
    return _Resp(status_code=204)


@app.middleware("http")
async def request_id_mw(request: Request, call_next):
    rid = request.headers.get("x-request-id") or new_id()
    start = time.time()
    try:
        resp = await call_next(request)
    finally:
        pass
    resp.headers["x-request-id"] = rid
    resp.headers["x-orkio-version"] = APP_VERSION
    return resp

@app.on_event("startup")
def _startup():
    # Hard safety gate: JWT secret must exist.
    require_secret()

    # DB is optional for smoke tests, but if configured we ensure tables exist.
    if ENGINE is not None:
        try:
            from .db import Base  # type: ignore
            Base.metadata.create_all(bind=ENGINE)
        except Exception:
            # Never crash startup for auto-create issues; health endpoint will reveal DB status.
            pass

    # ADMIN_API_KEY is optional. If not set, admin access is granted only via admin-role JWT.
    # (ADMIN_EMAILS controls who becomes admin on register/login.)
    return None


@app.get("/")
def root():
    # Railway default healthcheck may hit "/"
    return {"status": "ok", "service": "orkio-api", "version": APP_VERSION}

@app.get("/health")
def health_root():
    return {"status": "ok", "service": "orkio-api", "version": APP_VERSION}


@app.middleware("http")
async def audit_middleware(request: Request, call_next):
    start = time.time()
    response: Response = None  # type: ignore
    path = request.url.path
    # Skip noisy endpoints
    if path.startswith("/api/health"):
        return await call_next(request)
    try:
        response = await call_next(request)
        return response
    finally:
        try:
            # Only audit API routes
            if not path.startswith("/api/"):
                return
            latency_ms = int((time.time() - start) * 1000)
            status_code = int(getattr(response, "status_code", 0) or 0)
            rid = ensure_request_id(request)
            org = get_org(request.headers.get("x-org-slug"))
            # If auth token present, try resolve user id without failing request
            uid = None
            auth = request.headers.get("authorization")
            if auth:
                try:
                    token = auth.split(" ", 1)[1] if " " in auth else auth
                    payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
                    uid = payload.get("sub")
                except Exception:
                    uid = None
            # Avoid logging credentials
            meta = {"method": request.method}
            if SessionLocal is not None:
                _db = SessionLocal()
                try:
                    audit(db=_db, org_slug=org, user_id=uid, action="http.request", request_id=rid, path=path, status_code=status_code, latency_ms=latency_ms, meta=meta)
                finally:
                    _db.close()
        except Exception:
            pass

# ================================
# PATCH0100_8 — Landing Leads + Public Orkio Chat (no auth)
# ================================

class LeadIn(BaseModel):
    name: str
    email: str
    company: str
    role: Optional[str] = None
    segment: Optional[str] = None
    source: Optional[str] = "qr"

class LeadOut(BaseModel):
    ok: bool = True
    lead_id: str
    created_at: Any = None

@app.post("/api/leads", response_model=LeadOut)
def create_lead(inp: LeadIn, x_org_slug: Optional[str] = Header(default=None), request: Request = None, db: Session = Depends(get_db)):
    # public endpoint: org from header/default only (no JWT)
    org = get_org(x_org_slug)
    lead_id = new_id()
    ua = None
    try:
        ua = (request.headers.get("user-agent") if request else None)
    except Exception:
        ua = None
    lead = Lead(
        id=lead_id,
        org_slug=org,
        name=inp.name.strip(),
        email=inp.email.strip().lower(),
        company=inp.company.strip(),
        role=(inp.role.strip() if inp.role else None),
        segment=(inp.segment.strip() if inp.segment else None),
        source=(inp.source or "qr"),
        ua=ua,
        created_at=now_ts(),
    )
    db.add(lead)
    db.commit()
    try:
        audit(db, org, None, "lead.created", request_id="lead", path="/api/leads", status_code=200, latency_ms=0, meta={"lead_id": lead_id, "email": lead.email, "company": lead.company})
    except Exception:
        pass
    return {"ok": True, "lead_id": lead_id, "created_at": lead.created_at if lead.created_at else now_ts()}

class PublicChatIn(BaseModel):
    lead_id: str
    message: str
    thread_id: Optional[str] = None

class PublicChatOut(BaseModel):
    ok: bool = True
    thread_id: str
    reply: str
    meta: Optional[Dict[str, Any]] = None

@app.post("/api/public/chat", response_model=PublicChatOut)
def public_chat(inp: PublicChatIn, x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)

    # Ensure thread per lead
    tid = inp.thread_id
    if not tid:
        t = Thread(id=new_id(), org_slug=org, title=f"Lead {inp.lead_id}", created_at=now_ts())
        db.add(t)
        db.commit()
        tid = t.id

    # Store user message
    m_user = Message(
        id=new_id(),
        org_slug=org,
        thread_id=tid,
        role="user",
        content=(inp.message or "").strip(),
        created_at=now_ts(),
        agent_name="visitor",
    )
    db.add(m_user)
    db.commit()

    # Orkio CEO agent: pick default agent (by is_default or name match)
    orkio = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.is_default.desc(), Agent.created_at.asc())).scalars().first()
    if not orkio:
        ensure_core_agents(db, org)
        orkio = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.is_default.desc(), Agent.created_at.asc())).scalars().first()

    # Build a crisp system prompt (safe, salesy, short)
    system = (
        "You are Orkio, 'the CEO of CEOs'. "
        "You speak with confidence and clarity for enterprise decision-makers. "
        "Ask one sharp question at a time. "
        "Explain Orkio as enterprise-grade governed autonomy: evidence, governance, control. "
        "Never claim to have deployed inside their company. "
        "Always steer toward booking a demo."
    )

    user_msg = (inp.message or "").strip()

    # Call model (reuse internal openai helper if available) — fallback to deterministic reply
    reply_text = None
    try:
        # Use the same engine used by authenticated /api/chat
        reply_text = run_llm(db, org, orkio, system, user_msg, thread_id=tid, lead_id=inp.lead_id)  # may not exist; guarded
    except Exception:
        reply_text = None

    if not reply_text:
        # Deterministic fallback
        reply_text = (
            "I’m Orkio — the CEO of CEOs. "
            "To make this concrete: what is the #1 outcome you want AI to deliver in your organization — safely and auditable?"
        )

    # Store assistant message
    m_bot = Message(
        id=new_id(),
        org_slug=org,
        thread_id=tid,
        role="assistant",
        content=reply_text,
        created_at=now_ts(),
        agent_name=(orkio.name if orkio else "Orkio"),
    )
    db.add(m_bot)
    db.commit()

    try:
        audit(db, org, None, "public.chat", request_id="publicchat", path="/api/public/chat", status_code=200, latency_ms=0, meta={"lead_id": inp.lead_id, "thread_id": tid})
    except Exception:
        pass

    return {"ok": True, "thread_id": tid, "reply": reply_text, "meta": {"agent": (orkio.name if orkio else "Orkio")}}



@app.get("/api/health")
def health():
    return {"status": "ok", "db": "ok" if db_ok() else "down", "version": APP_VERSION, "rag": RAG_MODE}


@app.get("/api/meta")
def meta():
    return {"status": "ok", "patch": patch_id()}

@app.get("/api/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/health/db")
def health_db(db: Session = Depends(get_db)):
    try:
        db.execute(text("select 1"))
        return {"ok": True, "db": "ok"}
    except OperationalError as e:
        # Surface a clear error instead of generic 500
        raise HTTPException(status_code=503, detail=f"DB unavailable: {str(e).splitlines()[0]}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"DB check failed: {str(e).splitlines()[0]}")

@app.post("/api/auth/register", response_model=TokenOut)
def register(inp: RegisterIn, x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = (get_org(x_org_slug) if x_org_slug else (inp.tenant or default_tenant())).strip()
    email = inp.email.lower().strip()
    # auto-admin
    role = "admin" if email in admin_emails() else "user"

    existing = db.execute(select(User).where(User.org_slug == org, User.email == email)).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Email already registered")

    salt = new_salt()
    pw_hash = pbkdf2_hash(inp.password, salt)
    u = User(id=new_id(), org_slug=org, email=email, name=inp.name.strip(), role=role, salt=salt, pw_hash=pw_hash, created_at=now_ts())
    db.add(u)
    db.commit()
    try:
        audit(db, org, u.id, "user.register", request_id="reg", path="/api/auth/register", status_code=200, latency_ms=0, meta={"email": u.email})
    except Exception:
        pass

    token = mint_token({"sub": u.id, "org": org, "email": u.email, "name": u.name, "role": u.role, "approved_at": getattr(u, "approved_at", None)})
    try:
        audit(db, org, u.id, "user.login.success", request_id="login", path="/api/auth/login", status_code=200, latency_ms=0, meta={"email": u.email})
    except Exception:
        pass
    return {"access_token": token, "token_type": "bearer", "user": {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "approved_at": getattr(u, "approved_at", None)}}

@app.post("/api/auth/login", response_model=TokenOut)
def login(inp: LoginIn, x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = (get_org(x_org_slug) if x_org_slug else (inp.tenant or default_tenant())).strip()
    email = inp.email.lower().strip()
    u = db.execute(select(User).where(User.org_slug == org, User.email == email)).scalar_one_or_none()
    if not u or not verify_password(inp.password, u.salt, u.pw_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = mint_token({"sub": u.id, "org": org, "email": u.email, "name": u.name, "role": u.role, "approved_at": getattr(u, "approved_at", None)})
    return {"access_token": token, "token_type": "bearer", "user": {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "approved_at": getattr(u, "approved_at", None)}}

@app.get("/api/threads")
def list_threads(x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)

    # Ensure core agents exist (solo-supervised defaults)
    ensure_core_agents(db, org)
    rows = db.execute(select(Thread).where(Thread.org_slug == org).order_by(Thread.created_at.desc())).scalars().all()
    return [{"id": t.id, "title": t.title, "created_at": t.created_at} for t in rows]

@app.post("/api/threads")
def create_thread(inp: ThreadIn, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    t = Thread(id=new_id(), org_slug=org, title=inp.title, created_at=now_ts())
    db.add(t)
    db.commit()
    return {"id": t.id, "title": t.title, "created_at": t.created_at}

@app.patch("/api/threads/{thread_id}")
def rename_thread(thread_id: str, inp: ThreadUpdate, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    t = db.execute(select(Thread).where(Thread.org_slug == org, Thread.id == thread_id)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Thread not found")
    t.title = inp.title.strip()
    db.add(t)
    db.commit()
    return {"id": t.id, "title": t.title, "created_at": t.created_at}
@app.delete("/api/threads/{thread_id}")
def delete_thread(thread_id: str, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    t = db.execute(select(Thread).where(Thread.org_slug == org, Thread.id == thread_id)).scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail="Thread not found")
    db.execute(delete(Message).where(Message.org_slug == org, Message.thread_id == thread_id))
    db.execute(delete(File).where(File.org_slug == org, File.thread_id == thread_id))
    db.execute(delete(Thread).where(Thread.org_slug == org, Thread.id == thread_id))
    db.commit()
    try:
        audit(db, org, user.get("sub"), "chat.thread.deleted", request_id="thread", path="/api/threads/{thread_id}", status_code=200, latency_ms=0, meta={"thread_id": thread_id})
    except Exception:
        pass
    return {"ok": True}



@app.get("/api/messages")
def list_messages(thread_id: str, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    rows = db.execute(select(Message).where(Message.org_slug == org, Message.thread_id == thread_id).order_by(Message.created_at.asc())).scalars().all()
    return [{
        "id": m.id,
        "role": m.role,
        "content": m.content,
        "created_at": m.created_at,
        "user_id": getattr(m, "user_id", None),
        "user_name": getattr(m, "user_name", None),
        "agent_id": getattr(m, "agent_id", None),
        "agent_name": getattr(m, "agent_name", None),
    } for m in rows]


def _openai_answer(
    user_message: str,
    context_chunks: List[Dict[str, Any]],
    history: Optional[List[Dict[str, str]]] = None,
    system_prompt: Optional[str] = None,
    model_override: Optional[str] = None,
    temperature: Optional[float] = None,
) -> Optional[str]:
    """Answer using OpenAI Chat Completions, with optional thread history.

    history: list of {role: 'user'|'assistant'|'system', content: str}
    """
    key = os.getenv("OPENAI_API_KEY", "").strip()
    model = (model_override or os.getenv("OPENAI_MODEL", "gpt-4o-mini")).strip()
    if not key or OpenAI is None:
        return None
    client = OpenAI(api_key=key)

    # Build context string (RAG)
    ctx = ""
    for c in (context_chunks or [])[:6]:
        fn = c.get("filename") or c.get("file_id")
        ctx += f"\n\n[Arquivo: {fn}]\n{c.get('content','')}"

    system = system_prompt or "Você é o Orkio. Responda de forma objetiva. Use o contexto de documentos quando disponível."

    messages: List[Dict[str, str]] = []
    messages.append({"role": "system", "content": system})

    # Provide RAG context in a separate system message (keeps user message clean)
    if ctx.strip():
        messages.append({"role": "system", "content": f"Contexto de documentos (evidências):\n{ctx}"})

    # Add conversation history (if any)
    if history:
        for h in history[-24:]:
            r = (h.get("role") or "").strip()
            c = (h.get("content") or "").strip()
            if not r or not c:
                continue
            if r not in ("user", "assistant", "system"):
                r = "user"
            messages.append({"role": r, "content": c})

    # Finally, current user message
    messages.append({"role": "user", "content": user_message})

    try:
        kwargs = {"model": model, "messages": messages}
        if temperature is not None:
            kwargs["temperature"] = temperature
        r = client.chat.completions.create(**kwargs)
        return {"text": (r.choices[0].message.content or "").strip(), "usage": getattr(r, "usage", None), "model": model}
    except Exception:
        return None





@app.post("/api/chat", response_model=ChatOut)
def chat(
    inp: ChatIn,
    x_org_slug: Optional[str] = Header(default=None),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    org = get_request_org(user, x_org_slug)

    # Ensure thread
    tid = inp.thread_id
    if not tid:
        t = Thread(id=new_id(), org_slug=org, title="Nova conversa", created_at=now_ts())
        db.add(t)
        db.commit()
        tid = t.id

    # Parse @mentions to support multi-agent collaboration in the same thread
    mention_tokens = []
    try:
        mention_tokens = re.findall(r"@([A-Za-z0-9_\-]{2,64})", inp.message or "")
        # de-dup preserve order
        seen = set()
        mention_tokens = [m for m in mention_tokens if not (m.lower() in seen or seen.add(m.lower()))]
    except Exception:
        mention_tokens = []

    # Expand @Time to core team agents (Orkio, Chris, Orion)
    has_team = any(m.strip().lower() in ("time", "team") for m in (mention_tokens or []))

    # Load all agents once (for mention resolution)
    all_agents = db.execute(select(Agent).where(Agent.org_slug == org)).scalars().all()
    alias_to_agent = {}
    for a in all_agents:
        if not a or not a.name:
            continue
        full = a.name.strip().lower()
        alias_to_agent[full] = a
        first = full.split()[0] if full.split() else full
        if first:
            alias_to_agent.setdefault(first, a)


    # team_orchestration_v1: deterministic delegation workflow.
    # If user included @Team/@Time, we will run the full specialist team and then CEO synthesis.
    if has_team:
        # Prefer a single coordinator (Orkio) + fixed specialist set.
        orkio_agent = alias_to_agent.get("orkio (ceo)") or alias_to_agent.get("orkio")
        specialist_names = [
            "chris (vp/cfo)",
            "orion (cto)",
            "aurora (cmo)",
            "atlas (cro)",
            "themis (legal)",
            "gaia (accounting)",
            "hermes (coo)",
            "selene (people)",
        ]
        target_agents = []
        if orkio_agent:
            target_agents.append(orkio_agent)
        for sn in specialist_names:
            a = alias_to_agent.get(sn)
            if a:
                target_agents.append(a)
        # de-dup preserve order
        seen_ids=set()
        dedup=[]
        for a in target_agents:
            if a and a.id not in seen_ids:
                dedup.append(a); seen_ids.add(a.id)
        target_agents = dedup

    # Determine target agents (mentions > explicit agent_id > default agent)
    target_agents: List[Agent] = []
    if mention_tokens:
        for tok in mention_tokens:
            a = alias_to_agent.get(tok.strip().lower())
            if a:
                target_agents.append(a)

    if has_team:
        # Ensure the 3 core agents are included
        core_names = ["orkio (ceo)", "chris (vp/cfo)", "orion (cto)"]
        for cn in core_names:
            a = alias_to_agent.get(cn)
            if a:
                target_agents.append(a)

        # de-dup preserve order
        seen_ids=set()
        dedup=[]
        for a in target_agents:
            if a and a.id not in seen_ids:
                dedup.append(a)
                seen_ids.add(a.id)
        target_agents=dedup

    if not target_agents:
        # fallback to selected agent or default
        agent = None
        if inp.agent_id:
            agent = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == inp.agent_id)).scalar_one_or_none()
            if not agent:
                raise HTTPException(status_code=404, detail="Agent not found")
        else:
            agent = db.execute(select(Agent).where(Agent.org_slug == org, Agent.is_default == True)).scalar_one_or_none()
        if agent:
            target_agents = [agent]

    # Save user message
    m_user = Message(
        id=new_id(),
        org_slug=org,
        thread_id=tid,
        user_id=user.get("sub"),
        user_name=user.get("name"),
        role="user",
        content=inp.message,
        created_at=now_ts(),
    )
    db.add(m_user)
    db.commit()
    try:
        audit(db, org, user.get('sub'), 'chat.message.sent', request_id='chat', path='/api/chat', status_code=200, latency_ms=0, meta={'thread_id': tid})
    except Exception:
        pass

    # Build shared thread history for context (agents can see each other's messages)
    prev = db.execute(
        select(Message)
        .where(Message.org_slug == org, Message.thread_id == tid, Message.id != m_user.id)
        .order_by(Message.created_at.asc())
    ).scalars().all()

    history: List[Dict[str, str]] = []
    # Keep only the last ~24 messages
    prev = prev[-24:]
    for pm in prev:
        role = "assistant" if pm.role == "assistant" else ("system" if pm.role == "system" else "user")
        content = pm.content or ""
        if role == "assistant" and pm.agent_name:
            content = f"[@{pm.agent_name}] {content}"
        history.append({"role": role, "content": content})


    delegation_plan_v1 = None
    if has_team:
        try:
            ork = alias_to_agent.get("orkio (ceo)") or alias_to_agent.get("orkio")
            if ork:
                plan_prompt = (
                    "Você é Orkio (CEO). Crie um plano de execução curto para atender o pedido do usuário. "
                    "Responda em JSON com chaves: objective, assumptions (lista), tasks (lista de objetos com: agent, goal, output_format). "
                    "Se faltar informação crítica, inclua em questions (lista) no final."
                    "\n\nPedido do usuário:\n" + (inp.message or "")
                )
                obj = _openai_answer(plan_prompt, citations=[], history=history, system_prompt=ork.system_prompt, model_override=ork.model, temperature=0.2)
                txtp = (obj.get("text") if obj else "") or ""
                # try parse JSON from the text
                mjson = re.search(r'\{[\s\S]*\}', txtp)
                if mjson:
                    delegation_plan_v1 = json.loads(mjson.group(0))
        except Exception:
            delegation_plan_v1 = None

    # Determine top_k: use agent's rag_top_k if available, else input's top_k
    answers = []
    all_citations: List[Dict[str, Any]] = []

    # If no agent exists at all, still try to answer without system prompt
    if not target_agents:
        target_agents = [None]  # type: ignore

    for agent in target_agents:
        # Scoped knowledge (agent + linked agents) + thread-scoped temp files
        agent_file_ids: List[str] | None = None
        if agent:
            linked_agent_ids = get_linked_agent_ids(db, org, agent.id)
            scope_agent_ids = [agent.id] + linked_agent_ids
            agent_file_ids = get_agent_file_ids(db, org, scope_agent_ids)

            # Include thread-scoped temporary files (uploads with intent='chat')
            if tid:
                thread_file_ids = [
                    r[0]
                    for r in db.execute(
                        select(File.id).where(
                            File.org_slug == org,
                            File.scope_thread_id == tid,
                            File.origin == "chat",
                        )
                    ).all()
                ]
                if thread_file_ids:
                    agent_file_ids = list(dict.fromkeys((agent_file_ids or []) + thread_file_ids))

        effective_top_k = (agent.rag_top_k if agent and agent.rag_enabled else inp.top_k)

        citations: List[Dict[str, Any]] = []
        if (not agent) or agent.rag_enabled:
            citations = keyword_retrieve(db, org_slug=org, query=inp.message, top_k=effective_top_k, file_ids=agent_file_ids)

            # Fallback for summary-style requests
            if (not citations) and agent_file_ids:
                q = (inp.message or "").lower()
                if any(k in q for k in ["resumo", "resuma", "sumar", "summary", "sintet", "analis", "analise"]):
                    citations = rag_fallback_recent_chunks(db, org=org, file_ids=agent_file_ids, top_k=effective_top_k)

        # Determine temperature
        temperature = None
        if agent and agent.temperature:
            try:
                temperature = float(agent.temperature)
            except Exception:
                pass

        # specialist_task_v1: if this is a deterministic Team run, send a scoped task to each specialist.
        user_msg = inp.message
        if agent and has_team and delegation_plan_v1:
            try:
                tasks = delegation_plan_v1.get('tasks') or []
                tmatch = None
                for t in tasks:
                    an = (t.get('agent') or '').strip().lower()
                    if an and an in (agent.name or '').strip().lower():
                        tmatch = t
                        break
                if agent.name.strip().lower().startswith('orkio'):
                    user_msg = f"Você é Orkio (CEO). Coordene e depois consolide. Pedido do usuário: {inp.message}"
                else:
                    goal = (tmatch.get('goal') if tmatch else None) or 'Contribuir com sua especialidade.'
                    fmt = (tmatch.get('output_format') if tmatch else None) or 'Markdown com bullets e premissas.'
                    user_msg = (
                        f"Você é [{agent.name}] em uma execução orquestrada pelo CEO. "
                        f"Sua tarefa: {goal}\n"
                        f"Formato de saída: {fmt}\n\n"
                        f"Contexto/Pedido do usuário:\n{inp.message}"
                    )
            except Exception:
                pass

        # If this was a mention-driven multi-agent call, guide the agent to answer in its role
        if agent and mention_tokens and not has_team:
            user_msg = (
                f"Você foi acionado como [@{agent.name}] em um chat multi-agente. "
                f"Responda de forma objetiva e útil dentro do seu papel.\n\n"
                f"Mensagem do usuário: {inp.message}"
            )

        ans_obj = _openai_answer(
            user_msg,
            citations,
            history=history,
            system_prompt=(agent.system_prompt if agent else None),
            model_override=(agent.model if agent else None),
            temperature=temperature,
        )
        answer = (ans_obj.get("text") if ans_obj else None)

        if not answer:
            if citations:
                snippet = (citations[0].get("content") or "")[:600]
                fn = citations[0].get("filename") or citations[0].get("file_id")
                answer = f"Encontrei esta informação no documento ({fn}):\n\n{snippet}"
            else:
                answer = "Ainda não encontrei informação nos documentos enviados para responder com precisão. Você pode anexar um documento relacionado?"

        # Save assistant message for this agent
        m_ass = Message(
            id=new_id(),
            org_slug=org,
            thread_id=tid,
            role="assistant",
            content=answer,
            agent_id=(agent.id if agent else None),
            agent_name=(agent.name if agent else None),
            created_at=now_ts(),
        )
        db.add(m_ass)
        db.commit()
        try:
            audit(db, org, user.get('sub'), 'chat.message.generated', request_id='chat', path='/api/chat', status_code=200, latency_ms=0, meta={'thread_id': tid, 'agent_id': (agent.id if agent else None)})
        except Exception:
            pass

        # Persist token costs (admin dashboard)
        try:
            usage = (ans_obj.get("usage") if ans_obj else None)
            prompt_t = completion_t = total_t = 0
            usage_missing = False
            if usage is None:
                usage_missing = True
                prompt_t = estimate_tokens(user_msg or "")
                completion_t = estimate_tokens(answer or "")
                total_t = prompt_t + completion_t
                # Estimate tokens (best-effort) so the costs dashboard still works
                prompt_t = estimate_tokens(user_msg or "")
                completion_t = estimate_tokens(answer or "")
                total_t = prompt_t + completion_t
            elif isinstance(usage, dict):
                prompt_t = int(usage.get("prompt_tokens") or 0)
                completion_t = int(usage.get("completion_tokens") or 0)
                total_t = int(usage.get("total_tokens") or (prompt_t + completion_t) or 0)
            else:
                prompt_t = int(getattr(usage, "prompt_tokens", 0) or 0)
                completion_t = int(getattr(usage, "completion_tokens", 0) or 0)
                total_t = int(getattr(usage, "total_tokens", 0) or (prompt_t + completion_t) or 0)

            model_name = (ans_obj.get("model") if ans_obj else None) or (agent.model if agent else None) or os.getenv("OPENAI_MODEL")
            provider = "openai"
            # Pricing (USD) — automatic via in-memory PricingRegistry (TTL + safe fallback)
            try:
                registry = get_pricing_registry()
                cost_usd, pricing_meta = registry.compute_cost_usd(provider, model_name or "", prompt_t, completion_t)
            except Exception:
                logger.exception("COST_PRICING_FAILED")
                cost_usd, pricing_meta = 0.0, {"pricing_source": "error"}

            db.add(CostEvent(
                id=new_id(),
                org_slug=org,
                user_id=user.get("sub"),
                thread_id=tid,
                message_id=m_ass.id,
                agent_id=(agent.id if agent else None),
                provider=provider,
                model=model_name,
                prompt_tokens=prompt_t,
                completion_tokens=completion_t,
                total_tokens=total_t,
                cost_usd=cost_usd,
                usage_missing=usage_missing,
                meta=json.dumps({"streaming": bool(streaming), "model": model_name, **(pricing_meta or {})}, ensure_ascii=False),
                created_at=now_ts(),
            ))
            db.commit()
            try:
                audit(db, org, user.get('sub'), 'cost.event.recorded', request_id='cost', path='/api/chat', status_code=200, latency_ms=0,
                      meta={"thread_id": tid, "agent_id": (agent.id if agent else None), "provider": provider, "model": model_name, "prompt_tokens": prompt_t, "completion_tokens": completion_t, "total_tokens": total_t, "cost_usd": float(cost_usd), **(pricing_meta or {})})
            except Exception:
                logger.exception("AUDIT_COST_FAILED")
        except Exception:
            logger.exception("COST_EVENT_PERSIST_FAILED")

        if agent and len(target_agents) > 1:
            answers.append(f"[@{agent.name}] {answer}")
        else:
            answers.append(answer)

        # Keep citations from the first agent (or merge small)
        if citations and not all_citations:
            all_citations = citations


    # If this was a team/multi-agent run, add a final consolidation by Orkio (CEO)
    if len(target_agents) > 1 and (has_team or mention_tokens):
        orkio_agent = alias_to_agent.get("orkio (ceo)") or alias_to_agent.get("orkio")
        if orkio_agent:
            try:
                # Build a compact synthesis prompt using the agents' outputs
                parts = "\n\n".join([a for a in answers if a])
                synth_user = (
                    "Você é Orkio (CEO). Consolide as contribuições dos agentes em uma entrega final única, "
                    "bem estruturada e executável. Não repita tudo; sintetize. "
                    "Inclua: visão, objetivos, plano por etapas, riscos, checklist e próximo passo.\n\n"
                    f"Contribuições:\n{parts}"
                )
                synth_obj = _openai_answer(
                    synth_user,
                    citations=[],  # avoid injecting new RAG chunks here; just consolidate
                    history=history,
                    system_prompt=orkio_agent.system_prompt,
                    model_override=orkio_agent.model,
                    temperature=float(orkio_agent.temperature) if orkio_agent.temperature else 0.35,
                )
                synth = (synth_obj.get("text") if synth_obj else None)
                if synth:
                    m_synth = Message(
                        id=new_id(),
                        org_slug=org,
                        thread_id=tid,
                        role="assistant",
                        content=synth,
                        agent_id=orkio_agent.id,
                        agent_name=orkio_agent.name,
                        created_at=now_ts(),
                    )
                    db.add(m_synth)
                    db.commit()
                    try:
                        usage = (synth_obj.get("usage") if synth_obj else None)
                        if usage:
                            model_name = (synth_obj.get("model") if synth_obj else None) or orkio_agent.model or os.getenv("OPENAI_MODEL")
                            prompt_t = int(getattr(usage, "prompt_tokens", 0) or 0)
                            completion_t = int(getattr(usage, "completion_tokens", 0) or 0)
                            total_t = int(getattr(usage, "total_tokens", 0) or 0)
                            try:
                                registry = get_pricing_registry()
                                cost_usd, pricing_meta = registry.compute_cost_usd("openai", model_name or "", prompt_t, completion_t)
                            except Exception:
                                logger.exception("COST_PRICING_FAILED_SYNTH")
                                cost_usd, pricing_meta = 0.0, {"pricing_source": "error"}
                            db.add(CostEvent(
                                id=new_id(),
                                org_slug=org,
                                user_id=user.get("sub"),
                                thread_id=tid,
                                message_id=m_synth.id,
                                agent_id=orkio_agent.id,
                                provider="openai",
                                model=model_name,
                                prompt_tokens=prompt_t,
                                completion_tokens=completion_t,
                                total_tokens=total_t,
                                cost_usd=cost_usd,
                                usage_missing=False,
                                meta=json.dumps({"note": "synthesis", **(pricing_meta or {})}, ensure_ascii=False),
                                created_at=now_ts(),
                            ))
                            db.commit()
                            try:
                                audit(db, org, user.get('sub'), 'cost.event.recorded', request_id='cost', path='/api/chat', status_code=200, latency_ms=0,
                                      meta={"thread_id": tid, "agent_id": orkio_agent.id, "provider": "openai", "model": model_name, "prompt_tokens": prompt_t, "completion_tokens": completion_t, "total_tokens": total_t, "cost_usd": float(cost_usd), "note": "synthesis", **(pricing_meta or {})})
                            except Exception:
                                logger.exception("AUDIT_COST_FAILED")
                    except Exception:
                        logger.exception("COST_EVENT_PERSIST_FAILED_SYNTH")
                    answers.append(f"[@{orkio_agent.name} — Consolidação] {synth}")
            except Exception:
                # Never fail the chat due to consolidation
                pass

    combined = "\n\n---\n\n".join([a for a in answers if a])

    return {"thread_id": tid, "answer": combined, "citations": all_citations}


@app.post("/api/files/upload")
async def upload(
    file: UploadFile = UpFile(...),
    agent_id: Optional[str] = Form(None),
    agent_ids: Optional[str] = Form(None),
    thread_id: Optional[str] = Form(None),
    intent: Optional[str] = Form(None),
    institutional_request: bool = Form(False),
    link_all_agents: bool = Form(False),
    link_agent: bool = Form(True),
    x_agent_id: Optional[str] = Header(default=None, alias="X-Agent-Id"),
    x_org_slug: Optional[str] = Header(default=None),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    org = get_request_org(user, x_org_slug)
    try:
        filename = file.filename or "upload"
        raw = await file.read()
        if len(raw) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Arquivo muito grande (max 10MB)")

        resolved_agent_id = (agent_id or x_agent_id)
        # Parse multi-agent list (comma-separated IDs)
        resolved_agent_ids = []
        if agent_ids:
            try:
                resolved_agent_ids = [a.strip() for a in (agent_ids or "").split(",") if a.strip()]
            except Exception:
                resolved_agent_ids = []

        effective_intent = (intent or '').strip().lower() or ('agent' if (link_agent and resolved_agent_id) else 'chat')
        # Normalize intent
        if effective_intent == 'chat':
            # Chat intent is temporary; never link to agent knowledge
            link_agent = False

        if effective_intent not in ('chat','agent','institutional'):
            effective_intent = 'agent' if (link_agent and resolved_agent_id) else 'chat'

        is_institutional = (effective_intent == 'institutional')
        # Institutional B2 flow:
        # - Admin can upload as institutional directly
        # - Non-admin can request institutionalization; file remains available (thread-scoped) until approved
        is_admin_user = (user.get("role") == "admin")

        if link_all_agents:
            effective_intent = 'institutional'

        create_request = False
        if (effective_intent == 'institutional' or institutional_request) and (not is_admin_user):
            create_request = True
            effective_intent = 'chat'
            is_institutional = False
        elif (effective_intent == 'institutional') and is_admin_user:
            is_institutional = True

        f = File(
            id=new_id(),
            org_slug=org,
            thread_id=thread_id if effective_intent == 'chat' else None,
            uploader_id=user.get("sub"),
            uploader_name=user.get("name"),
            uploader_email=user.get("email"),
            filename=filename,
            original_filename=filename,
            origin=effective_intent,
            scope_thread_id=thread_id if effective_intent == 'chat' else None,
            scope_agent_id=resolved_agent_id if effective_intent == 'agent' else None,
            mime_type=file.content_type,
            size_bytes=len(raw),
            content=raw,
            extraction_failed=False,
            is_institutional=is_institutional,
            created_at=now_ts(),
        )
        db.add(f)
        db.commit()

        # Create chat-visible upload event immediately (thread intent)
        if effective_intent == "chat" and thread_id:
            try:
                ts = now_ts()
                who = (user.get("name") or user.get("email") or "Usuário")
                email = (user.get("email") or "")
                # DD/MM/AAAA HH:MM (UTC) — frontend can reformat if desired
                when = time.strftime("%d/%m/%Y %H:%M", time.gmtime(int(ts)))
                visible_text = f"📎 Upload: \"{filename}\" • por {who}{(' / ' + email) if (email and email not in who) else ''} • {when}"
                payload = {
                    "kind": "upload",
                    "type": "file_upload",
                    "file_id": f.id,
                    "filename": f.filename,
                    "size": int(f.size_bytes or 0),
                    "mime": f.mime_type,
                    "uploader_id": user.get("sub"),
                    "uploader_name": user.get("name"),
                    "uploader_email": user.get("email"),
                    "ts": ts,
                    "text": visible_text,
                }
                ev = Message(
                    id=new_id(),
                    org_slug=org,
                    thread_id=thread_id,
                    user_id=user.get("sub"),
                    user_name=who,
                    role="system",
                    content=visible_text + "\n\nORKIO_EVENT:" + json.dumps(payload, ensure_ascii=False),
                    created_at=ts,
                )
                db.add(ev)
                db.commit()
                try:
                    audit(db, org, user.get("sub"), "chat.file.uploaded", request_id="upload", path="/api/files/upload", status_code=200, latency_ms=0,
                          meta={"thread_id": thread_id, "file_id": f.id, "filename": f.filename, "uploader_email": user.get("email"), "ts": ts})
                except Exception:
                    logger.exception("AUDIT_UPLOAD_CHAT_FAILED")
            except Exception:
                logger.exception("UPLOAD_CHAT_EVENT_FAILED")


        # Link file to agent knowledge based on selection
        try:
            # Institutional (admin): link to ALL agents in the org
            if is_institutional and is_admin_user:
                ensure_core_agents(db, org)
                all_agents = db.execute(select(Agent).where(Agent.org_slug == org)).scalars().all()
                for ag in all_agents:
                    existing = db.execute(
                        select(AgentKnowledge).where(
                            AgentKnowledge.org_slug == org,
                            AgentKnowledge.agent_id == ag.id,
                            AgentKnowledge.file_id == f.id,
                        )
                    ).scalar_one_or_none()
                    if not existing:
                        db.add(AgentKnowledge(id=new_id(), org_slug=org, agent_id=ag.id, file_id=f.id, created_at=now_ts()))
                db.commit()

            # Explicit multi-agent linking
            if resolved_agent_ids:
                for aid in resolved_agent_ids:
                    ag = db.get(Agent, aid)
                    if not ag or ag.org_slug != org:
                        continue
                    existing = db.execute(
                        select(AgentKnowledge).where(
                            AgentKnowledge.org_slug == org,
                            AgentKnowledge.agent_id == ag.id,
                            AgentKnowledge.file_id == f.id,
                        )
                    ).scalar_one_or_none()
                    if not existing:
                        db.add(AgentKnowledge(id=new_id(), org_slug=org, agent_id=ag.id, file_id=f.id, created_at=now_ts()))
                db.commit()

            # Single-agent link (legacy)
            if link_agent and resolved_agent_id:
                ag = db.get(Agent, resolved_agent_id)
                if ag and ag.org_slug == org:
                    existing = db.execute(
                        select(AgentKnowledge).where(
                            AgentKnowledge.org_slug == org,
                            AgentKnowledge.agent_id == ag.id,
                            AgentKnowledge.file_id == f.id,
                        )
                    ).scalar_one_or_none()
                    if not existing:
                        db.add(AgentKnowledge(id=new_id(), org_slug=org, agent_id=ag.id, file_id=f.id, created_at=now_ts()))
                    db.commit()
        except Exception:
            pass

        # Non-admin institutional request: create a pending approval record
        if create_request:
            try:
                db.add(FileRequest(
                    id=new_id(),
                    org_slug=org,
                    file_id=f.id,
                    requested_by_user_id=user.get("sub"),
                    requested_by_user_name=user.get("name"),
                    status="pending",
                    created_at=now_ts(),
                    resolved_at=None,
                    resolved_by_admin_id=None,
                ))
                db.commit()
            except Exception:
                pass

        extracted_chars = 0
        text_content = ""
        try:
            text_content, extracted_chars = extract_text(filename, raw)
            ft = FileText(id=new_id(), org_slug=org, file_id=f.id, text=text_content, extracted_chars=extracted_chars, created_at=now_ts())
            db.add(ft)

            # Chunking (deterministic)
            chunk_chars = int(os.getenv("RAG_CHUNK_CHARS", "1200"))
            overlap = int(os.getenv("RAG_CHUNK_OVERLAP", "200"))
            text_len = len(text_content)
            idx = 0
            pos = 0
            while pos < text_len:
                end = min(text_len, pos + chunk_chars)
                chunk = text_content[pos:end].strip()
                if chunk:
                    db.add(FileChunk(id=new_id(), org_slug=org, file_id=f.id, idx=idx, content=chunk, created_at=now_ts()))
                    idx += 1
                if end >= text_len:
                    break
                pos = max(0, end - overlap)

            db.commit()
        except Exception:
            f.extraction_failed = True
            db.add(f)
            db.commit()

        # (Upload event is created immediately after file commit for thread uploads.)

        # Audit high-value event
        try:
            audit(db=db, org_slug=org, user_id=user.get("sub"), action="file.uploaded", request_id=new_id(), path="/api/files/upload", status_code=200, latency_ms=0, meta={"filename": f.filename, "size_bytes": f.size_bytes, "intent": effective_intent, "thread_id": thread_id})
        except Exception:
            pass

        return {"file_id": f.id, "filename": f.filename, "status": "stored", "extracted_chars": extracted_chars}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"upload_failed: {e.__class__.__name__}: {str(e)}")

@app.get("/api/files")
def list_files(x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    rows = db.execute(select(File).where(File.org_slug == org).order_by(File.created_at.desc())).scalars().all()
    return [{
        "id": f.id,
        "filename": f.filename,
        "size_bytes": f.size_bytes,
        "extraction_failed": f.extraction_failed,
        "created_at": f.created_at,
        "origin": getattr(f, "origin", None),
        "thread_id": getattr(f, "thread_id", None),
        "uploader_name": getattr(f, "uploader_name", None),
        "uploader_email": getattr(f, "uploader_email", None),
    } for f in rows]


@app.post("/api/tools/manus/run")
def manus_run(inp: ManusRunIn, x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Optional connector for Manus (feature-flagged).

    Env:
      - MANUS_ENABLED=1
      - MANUS_URL=https://... (base url)
      - MANUS_API_KEY=...
    """
    org = get_request_org(user, x_org_slug)
    enabled = (os.getenv("MANUS_ENABLED", "").strip().lower() in ("1", "true", "yes"))
    if not enabled:
        raise HTTPException(status_code=501, detail="manus_not_enabled")

    url = (os.getenv("MANUS_URL", "").strip() or "").rstrip("/")
    key = (os.getenv("MANUS_API_KEY", "").strip() or "")
    if not url or not key:
        raise HTTPException(status_code=500, detail="manus_not_configured")

    ts = now_ts()
    task_preview = (inp.task or "").strip().replace("\n", " ")[:180]
    try:
        audit(db, org, user.get("sub"), "manus.run.requested", request_id="manus", path="/api/tools/manus/run", status_code=200, latency_ms=0,
              meta={"task_preview": task_preview, "ts": ts})
    except Exception:
        logger.exception("AUDIT_MANUS_REQUEST_FAILED")

    import urllib.request

    payload = {
        "task": inp.task,
        "context": inp.context or {},
        "org_slug": org,
        "requested_by": {
            "user_id": user.get("sub"),
            "name": user.get("name"),
            "email": user.get("email"),
            "role": user.get("role"),
        },
        "ts": ts,
    }

    req = urllib.request.Request(
        url + "/run",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "X-Org-Slug": org,
        },
        method="POST",
    )

    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8", errors="ignore")
            try:
                result = json.loads(raw) if raw else {}
            except Exception:
                result = {"raw": raw}
        latency_ms = int((time.time() - start) * 1000)
        try:
            audit(db, org, user.get("sub"), "manus.run.completed", request_id="manus", path="/api/tools/manus/run", status_code=200, latency_ms=latency_ms,
                  meta={"task_preview": task_preview, "ts": ts, "latency_ms": latency_ms})
        except Exception:
            logger.exception("AUDIT_MANUS_COMPLETE_FAILED")
        return {"ok": True, "result": result}
    except Exception as e:
        latency_ms = int((time.time() - start) * 1000)
        try:
            audit(db, org, user.get("sub"), "manus.run.failed", request_id="manus", path="/api/tools/manus/run", status_code=502, latency_ms=latency_ms,
                  meta={"task_preview": task_preview, "ts": ts, "latency_ms": latency_ms, "error": f"{e.__class__.__name__}: {str(e)}"})
        except Exception:
            logger.exception("AUDIT_MANUS_FAIL_FAILED")
        raise HTTPException(status_code=502, detail="manus_call_failed")

# --- Admin ---
@app.get("/api/admin/overview")
def admin_overview(_admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    return {
        "tenants": db.execute(select(func.count(func.distinct(User.org_slug)))).scalar_one(),
        "users": db.execute(select(func.count(User.id))).scalar_one(),
        "threads": db.execute(select(func.count(Thread.id))).scalar_one(),
        "messages": db.execute(select(func.count(Message.id))).scalar_one(),
        "files": db.execute(select(func.count(File.id))).scalar_one(),
    }


@app.post("/api/admin/debug/write-test")
def admin_debug_write_test(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    admin = _admin if isinstance(_admin, dict) else {}
    now = now_ts()
    # 1) Insert a cost_event
    try:
        db.add(CostEvent(
            id=new_id(),
            org_slug=org,
            user_id=admin.get("sub"),
            thread_id=None,
            message_id=None,
            agent_id=None,
            provider="debug",
            model="debug",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost_usd=0,
            usage_missing=False,
            meta=json.dumps({"debug": True}, ensure_ascii=False),
            created_at=now,
        ))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("DEBUG_WRITE_COST_FAILED")
        raise HTTPException(status_code=500, detail="debug_write_cost_failed")

    # 2) Insert a system message event (thread optional)
    try:
        # if there is at least one thread, attach to most recent
        tid = db.execute(select(Thread.id).where(Thread.org_slug==org).order_by(Thread.created_at.desc())).scalars().first()
        if tid:
            payload = {"type":"file_upload","file_id":"debug","filename":"debug.txt","user_name":admin.get("name") or admin.get("email") or "admin","user_id":admin.get("sub"),"created_at":now,"ts":now}
            db.add(Message(
                id=new_id(),
                org_slug=org,
                thread_id=tid,
                user_id=admin.get("sub"),
                user_name=admin.get("name") or admin.get("email"),
                role="system",
                content="ORKIO_EVENT:"+json.dumps(payload, ensure_ascii=False),
                agent_id=None,
                agent_name=None,
                created_at=now,
            ))
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("DEBUG_WRITE_EVENT_FAILED")
        raise HTTPException(status_code=500, detail="debug_write_event_failed")

    # 3) Return counts
    c = db.execute(select(func.count(CostEvent.id)).where(CostEvent.org_slug==org)).scalar_one()
    m = db.execute(select(func.count(Message.id)).where(Message.org_slug==org, Message.role=="system", Message.content.like("ORKIO_EVENT:%"))).scalar_one()
    return {"ok": True, "org_slug": org, "cost_events": int(c), "event_messages": int(m)}



@app.get("/api/admin/users")
def admin_users(status: str = "all", _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    q = select(User).where(User.org_slug == org)
    if status == "pending":
        q = q.where(User.approved_at == None)  # noqa: E711
    elif status == "approved":
        q = q.where(User.approved_at != None)  # noqa: E711
    rows = db.execute(q.order_by(User.created_at.desc()).limit(500)).scalars().all()
    return [{
        "id": u.id,
        "org_slug": u.org_slug,
        "email": u.email,
        "name": u.name,
        "role": u.role,
        "created_at": u.created_at,
        "approved_at": getattr(u, "approved_at", None),
    } for u in rows]



@app.post("/api/admin/users/{user_id}/approve")
def admin_approve_user(
    user_id: str,
    _admin=Depends(require_admin_access),
    x_org_slug: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    org = get_org(x_org_slug)
    admin = _admin if isinstance(_admin, dict) else {}
    u = db.execute(select(User).where(User.id == user_id, User.org_slug == org)).scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    u.approved_at = now_ts()
    db.add(u)
    db.commit()
    try:
        audit(
            db=db,
            org_slug=org,
            user_id=admin.get("sub"),
            action="admin.user.approve",
            request_id="admin",
            path=f"/api/admin/users/{user_id}/approve",
            status_code=200,
            latency_ms=0,
            meta={"user_id": u.id, "email": u.email},
        )
    except Exception:
        pass
    return {"ok": True, "id": u.id, "approved_at": u.approved_at}

@app.post("/api/admin/users/{user_id}/reject")
def admin_reject_user(
    user_id: str,
    _admin=Depends(require_admin_access),
    x_org_slug: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    org = get_org(x_org_slug)
    admin = _admin if isinstance(_admin, dict) else {}
    u = db.execute(select(User).where(User.id == user_id, User.org_slug == org)).scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    # Hard reject: delete user (they can re-register if needed)
    db.execute(delete(User).where(User.id == user_id, User.org_slug == org))
    db.commit()
    try:
        audit(
            db=db,
            org_slug=org,
            user_id=admin.get("sub"),
            action="admin.user.reject",
            request_id="admin",
            path=f"/api/admin/users/{user_id}/reject",
            status_code=200,
            latency_ms=0,
            meta={"user_id": u.id, "email": u.email},
        )
    except Exception:
        pass
    return {"ok": True, "id": user_id}


@app.post("/api/admin/users/{user_id}/reject")
def admin_reject_user(user_id: str, _admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    u = db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    if not u:
        raise HTTPException(status_code=404, detail="User not found")
    db.delete(u)
    db.commit()
    return {"ok": True}

@app.get("/api/admin/file-requests")
def admin_file_requests(status: str = "pending", _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    q = select(FileRequest).where(FileRequest.org_slug == org)
    if status != "all":
        q = q.where(FileRequest.status == status)
    rows = db.execute(q.order_by(FileRequest.created_at.desc()).limit(400)).scalars().all()
    return [{
        "id": r.id,
        "org_slug": r.org_slug,
        "file_id": r.file_id,
        "requested_by_user_id": r.requested_by_user_id,
        "requested_by_user_name": r.requested_by_user_name,
        "status": r.status,
        "created_at": r.created_at,
        "resolved_at": r.resolved_at,
        "resolved_by_admin_id": r.resolved_by_admin_id,
    } for r in rows]

@app.post("/api/admin/file-requests/{req_id}/approve")
def admin_approve_file_request(req_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    r = db.execute(select(FileRequest).where(FileRequest.org_slug == org, FileRequest.id == req_id)).scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    if r.status != "pending":
        return {"ok": True, "status": r.status}

    f = db.get(File, r.file_id)
    if not f or f.org_slug != org:
        raise HTTPException(status_code=404, detail="File not found")

    f.is_institutional = True
    f.origin = "institutional"
    db.add(f)

    ensure_core_agents(db, org)
    all_agents = db.execute(select(Agent).where(Agent.org_slug == org)).scalars().all()
    for ag in all_agents:
        existing = db.execute(
            select(AgentKnowledge).where(
                AgentKnowledge.org_slug == org,
                AgentKnowledge.agent_id == ag.id,
                AgentKnowledge.file_id == f.id,
            )
        ).scalar_one_or_none()
        if not existing:
            db.add(AgentKnowledge(id=new_id(), org_slug=org, agent_id=ag.id, file_id=f.id, created_at=now_ts()))

    r.status = "approved"
    r.resolved_at = now_ts()
    r.resolved_by_admin_id = user.get("sub")
    db.add(r)
    db.commit()
    return {"ok": True, "status": r.status}

@app.post("/api/admin/file-requests/{req_id}/reject")
def admin_reject_file_request(req_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    r = db.execute(select(FileRequest).where(FileRequest.org_slug == org, FileRequest.id == req_id)).scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Request not found")
    if r.status != "pending":
        return {"ok": True, "status": r.status}

    r.status = "rejected"
    r.resolved_at = now_ts()
    r.resolved_by_admin_id = user.get("sub")
    db.add(r)
    db.commit()
    return {"ok": True, "status": r.status}

@app.get("/api/admin/files")
def admin_files(institutional_only: bool = False, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    q = select(File).where(File.org_slug == org)
    if institutional_only:
        q = q.where(File.is_institutional == True)
    rows = db.execute(q.order_by(File.created_at.desc()).limit(200)).scalars().all()
    return [{
        "id": f.id,
        "org_slug": f.org_slug,
        "filename": f.filename,
        "size_bytes": f.size_bytes,
        "extraction_failed": f.extraction_failed,
        "is_institutional": getattr(f, "is_institutional", False),
        "origin": getattr(f, "origin", None),
        "thread_id": getattr(f, "thread_id", None),
        "uploader_id": getattr(f, "uploader_id", None),
        "uploader_name": getattr(f, "uploader_name", None),
        "uploader_email": getattr(f, "uploader_email", None),
        "created_at": f.created_at,
    } for f in rows]



@app.get("/api/admin/costs")
def admin_costs(days: int = 7, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    days = max(1, min(int(days or 7), 90))
    since = now_ts() - (days * 86400)

    total_events = db.execute(select(func.count()).select_from(CostEvent).where(CostEvent.org_slug == org, CostEvent.created_at >= since)).scalar() or 0
    missing = db.execute(select(func.count()).select_from(CostEvent).where(CostEvent.org_slug == org, CostEvent.created_at >= since, CostEvent.usage_missing == True)).scalar() or 0

    rows = db.execute(
        select(
            CostEvent.agent_id,
            func.count().label("events"),
            func.sum(CostEvent.total_tokens).label("total_tokens"),
            func.sum(CostEvent.prompt_tokens).label("prompt_tokens"),
            func.sum(CostEvent.completion_tokens).label("completion_tokens"),
            func.sum(CostEvent.cost_usd).label("cost_usd"),
        ).where(
            CostEvent.org_slug == org,
            CostEvent.created_at >= since,
        ).group_by(CostEvent.agent_id)
    ).all()

    total = db.execute(
        select(
            func.sum(CostEvent.total_tokens),
            func.sum(CostEvent.prompt_tokens),
            func.sum(CostEvent.completion_tokens),
            func.sum(CostEvent.cost_usd),
        ).where(CostEvent.org_slug == org, CostEvent.created_at >= since)
    ).first()

    agent_map = {a.id: a.name for a in db.execute(select(Agent).where(Agent.org_slug == org)).scalars().all()}
    per_agent = []
    for r in rows:
        aid = r[0]
        per_agent.append({
            "agent_id": aid,
            "agent_name": agent_map.get(aid, "N/A") if aid else "N/A",
            "events": int(r[1] or 0),
            "total_tokens": int(r[2] or 0),
            "prompt_tokens": int(r[3] or 0),
            "completion_tokens": int(r[4] or 0),
            "cost_usd": float(r[5] or 0),
        })

    return {
        "org_slug": org,
        "days": days,
        "since": since,
        "events": int(total_events),
        "usage_missing_events": int(missing),
        "total": {
            "total_tokens": int((total[0] or 0) if total else 0),
            "prompt_tokens": int((total[1] or 0) if total else 0),
            "completion_tokens": int((total[2] or 0) if total else 0),
            "cost_usd": float((total[3] or 0) if total else 0),
        },
        "per_agent": sorted(per_agent, key=lambda x: x["events"], reverse=True),
    }
@app.post("/api/admin/files/upload")
async def admin_upload_file(file: UploadFile = UpFile(...), x_org_slug: Optional[str] = Header(default=None), admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    """
    Upload institutional document (global) that can be linked to multiple agents.
    It is NOT auto-linked to any agent.
    """
    org = get_org(x_org_slug)
    filename = file.filename or "upload"
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Arquivo muito grande (max 10MB)")

    f = File(
        id=new_id(),
        org_slug=org,
        thread_id=None,
        uploader_id=admin.get("sub"),
        uploader_name=admin.get("name") or "admin",
        uploader_email=admin.get("email"),
        filename=filename,
        original_filename=filename,
        origin="institutional",
        mime_type=file.content_type,
        size_bytes=len(raw),
        content=raw,
        extraction_failed=False,
        is_institutional=True,
        created_at=now_ts(),
    )
    db.add(f)
    db.commit()

    extracted_chars = 0
    text_content = ""
    try:
        text_content, extracted_chars = extract_text(filename, raw)
        ft = FileText(id=new_id(), org_slug=org, file_id=f.id, text=text_content, extracted_chars=extracted_chars, created_at=now_ts())
        db.add(ft)

        # Chunking (deterministic)
        chunk_chars = int(os.getenv("RAG_CHUNK_CHARS", "1200"))
        overlap = int(os.getenv("RAG_CHUNK_OVERLAP", "200"))
        text_len = len(text_content)
        idx = 0
        pos = 0
        while pos < text_len:
            end = min(text_len, pos + chunk_chars)
            chunk = text_content[pos:end].strip()
            if chunk:
                db.add(FileChunk(id=new_id(), org_slug=org, file_id=f.id, idx=idx, content=chunk, created_at=now_ts()))
                idx += 1
            if end >= text_len:
                break
            pos = max(0, end - overlap)

        db.commit()
    except Exception:
        f.extraction_failed = True
        db.add(f)
        db.commit()

    # audit
    try:
        audit(db, org_slug=org, user_id=None, action="admin_file_upload", request_id="admin", path="/api/admin/files/upload", status_code=200, latency_ms=0, meta={"file_id": f.id, "filename": f.filename, "is_institutional": True})
    except Exception:
        pass

    return {"file_id": f.id, "filename": f.filename, "status": "stored", "is_institutional": True, "extracted_chars": extracted_chars}
@app.get("/api/admin/costs/health")
def admin_costs_health(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    last = db.execute(select(CostEvent).where(CostEvent.org_slug == org).order_by(CostEvent.created_at.desc()).limit(1)).scalars().first()
    since = now_ts() - 86400
    cnt = db.execute(select(func.count()).select_from(CostEvent).where(CostEvent.org_slug == org, CostEvent.created_at >= since)).scalar()
    miss = db.execute(select(func.count()).select_from(CostEvent).where(CostEvent.org_slug == org, CostEvent.created_at >= since, CostEvent.usage_missing == True)).scalar()
    return {
        "ok": True,
        "org_slug": org,
        "count_24h": int(cnt or 0),
        "usage_missing_24h": int(miss or 0),
        "last_event_at": getattr(last, "created_at", None),
        "last_model": getattr(last, "model", None),
    }



@app.get("/api/admin/audit")
def admin_audit(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(AuditLog).where(AuditLog.org_slug == org).order_by(AuditLog.created_at.desc()).limit(200)).scalars().all()
    out = []
    for a in rows:
        try:
            meta = json.loads(a.meta) if a.meta else {}
        except Exception:
            meta = {}
        out.append(
            {
                "id": a.id,
                "org_slug": a.org_slug,
                "user_id": a.user_id,
                "action": a.action,
                "meta": meta,
                "request_id": a.request_id,
                "path": a.path,
                "status_code": a.status_code,
                "latency_ms": a.latency_ms,
                "created_at": a.created_at,
            }
        )
    return out
@app.get("/api/admin/audit/health")
def admin_audit_health(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    last = db.execute(select(AuditLog).where(AuditLog.org_slug == org).order_by(AuditLog.created_at.desc()).limit(1)).scalars().first()
    since = now_ts() - 86400
    cnt = db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.org_slug == org, AuditLog.created_at >= since)).scalar()
    return {
        "ok": True,
        "org_slug": org,
        "count_24h": int(cnt or 0),
        "last_event_at": getattr(last, "created_at", None),
        "last_action": getattr(last, "action", None),
    }




class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: Optional[str] = Field(default=None, max_length=400)
    system_prompt: str = Field(default="", max_length=20000)
    model: Optional[str] = Field(default=None, max_length=80)
    embedding_model: Optional[str] = Field(default=None, max_length=80)
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    rag_enabled: bool = True
    rag_top_k: int = Field(default=6, ge=1, le=20)
    is_default: bool = False

class AgentLinkIn(BaseModel):
    file_id: str
    enabled: bool = True

class AgentToAgentLinkIn(BaseModel):
    target_agent_ids: List[str] = Field(default_factory=list)
    mode: str = Field(default="consult")  # consult|delegate

class DelegateIn(BaseModel):
    source_agent_id: str = Field(min_length=1)
    target_agent_id: str = Field(min_length=1)
    instruction: str = Field(min_length=1, max_length=8000)
    create_thread: bool = True
    thread_title: Optional[str] = None



@app.post("/api/agents/delegate")
def agent_delegate(inp: DelegateIn, x_org_slug: Optional[str] = Header(default=None), _admin=Depends(require_admin_access), db: Session = Depends(get_db)):
    """Send a one-way instruction from source agent to target agent. Requires AgentLink(mode='delegate') enabled."""
    org = get_org(x_org_slug)

    source_agent_id = (inp.source_agent_id or "").strip()
    target_agent_id = (inp.target_agent_id or "").strip()
    if not source_agent_id or not target_agent_id:
        raise HTTPException(status_code=400, detail="source_agent_id and target_agent_id required")

    src = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == source_agent_id)).scalar_one_or_none()
    if not src:
        raise HTTPException(status_code=404, detail="Source agent not found")
    tgt = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == target_agent_id)).scalar_one_or_none()
    if not tgt:
        raise HTTPException(status_code=404, detail="Target agent not found")

    link = db.execute(
        select(AgentLink).where(
            AgentLink.org_slug == org,
            AgentLink.source_agent_id == source_agent_id,
            AgentLink.target_agent_id == target_agent_id,
            AgentLink.enabled == True,
            AgentLink.mode == "delegate",
        )
    ).scalar_one_or_none()
    if not link:
        raise HTTPException(status_code=403, detail="No delegate link from source to target")

    tid = None
    if inp.create_thread:
        title = (inp.thread_title or f"Instrução de {source_agent_id}").strip()[:200]
        t = Thread(id=new_id(), org_slug=org, title=title, created_at=now_ts())
        db.add(t)
        db.commit()
        tid = t.id

    sys_msg = Message(id=new_id(), org_slug=org, thread_id=tid, role="system", content=f"[delegate] source_agent_id={source_agent_id}", created_at=now_ts())
    usr_msg = Message(id=new_id(), org_slug=org, thread_id=tid, role="user", content=inp.instruction, created_at=now_ts())
    db.add(sys_msg); db.add(usr_msg); db.commit()

    citations: List[Dict[str, Any]] = []
    if tgt and tgt.rag_enabled:
        agent_file_ids = get_agent_file_ids(db, org, [target_agent_id])
        citations = keyword_retrieve(db, org_slug=org, query=inp.instruction, top_k=int(tgt.rag_top_k or 6), file_ids=agent_file_ids)

    answer = _openai_answer(
        inp.instruction,
        citations,
        system_prompt=tgt.system_prompt if tgt else None,
        model_override=tgt.model if tgt else None,
        temperature=float(tgt.temperature) if (tgt and tgt.temperature is not None) else None,
    ) or "Recebido. Vou seguir as orientações."

    ass_msg = Message(id=new_id(), org_slug=org, thread_id=tid, role="assistant", content=answer, agent_id=agent.id if agent else None, agent_name=agent.name if agent else None, created_at=now_ts())
    db.add(ass_msg); db.commit()

    try:
        audit(db, org_slug=org, user_id=None, action="agent_delegate", request_id="delegate", path="/api/agents/delegate", status_code=200, latency_ms=0, meta={"source_agent_id": source_agent_id, "target_agent_id": target_agent_id})
    except Exception:
        pass

    return {"ok": True, "thread_id": tid, "answer": answer, "citations": citations}

@app.get("/api/agents")
def list_agents(x_org_slug: Optional[str] = Header(default=None), user=Depends(get_current_user), db: Session = Depends(get_db)):
    org = get_request_org(user, x_org_slug)
    ensure_core_agents(db, org)
    rows = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.updated_at.desc())).scalars().all()
    return [{"id": a.id, "name": a.name, "description": a.description, "rag_enabled": a.rag_enabled, "rag_top_k": a.rag_top_k, "model": a.model, "temperature": a.temperature, "is_default": a.is_default, "updated_at": a.updated_at} for a in rows]



@app.get("/api/admin/agents/{agent_id}/links")
def admin_get_agent_links(agent_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(
        select(AgentLink).where(
            AgentLink.org_slug == org,
            AgentLink.source_agent_id == agent_id,
            AgentLink.enabled == True,
        ).order_by(AgentLink.created_at.desc())
    ).scalars().all()
    return [{"id": r.id, "source_agent_id": r.source_agent_id, "target_agent_id": r.target_agent_id, "mode": r.mode, "enabled": r.enabled, "created_at": r.created_at} for r in rows]

@app.put("/api/admin/agents/{agent_id}/links")
def admin_put_agent_links(agent_id: str, inp: AgentToAgentLinkIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    # ensure agent exists
    src = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not src:
        raise HTTPException(status_code=404, detail="Agent not found")

    # disable existing links
    existing = db.execute(select(AgentLink).where(AgentLink.org_slug == org, AgentLink.source_agent_id == agent_id)).scalars().all()
    for e in existing:
        e.enabled = False
        db.add(e)

    # validate targets (same org)
    targets: List[str] = []
    if inp.target_agent_ids:
        targets = db.execute(select(Agent.id).where(Agent.org_slug == org, Agent.id.in_(inp.target_agent_ids))).scalars().all()

    mode = (inp.mode or "consult").strip() or "consult"
    count = 0
    for tid in targets:
        if tid == agent_id:
            continue
        db.add(AgentLink(id=new_id(), org_slug=org, source_agent_id=agent_id, target_agent_id=tid, mode=mode, enabled=True, created_at=now_ts()))
        count += 1

    db.commit()
    return {"ok": True, "count": count}

@app.get("/api/admin/agents")
def admin_agents(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    # Admin can list per-org (from header) or all if header omitted in single-tenant mode
    org = get_org(x_org_slug)
    rows = db.execute(select(Agent).where(Agent.org_slug == org).order_by(Agent.updated_at.desc()).limit(200)).scalars().all()
    return [{"id": a.id, "org_slug": a.org_slug, "name": a.name, "description": a.description, "system_prompt": a.system_prompt, "rag_enabled": a.rag_enabled, "rag_top_k": a.rag_top_k, "model": a.model, "embedding_model": a.embedding_model, "temperature": a.temperature, "is_default": a.is_default, "created_at": a.created_at, "updated_at": a.updated_at} for a in rows]

@app.post("/api/admin/agents")
def admin_create_agent(inp: AgentIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    ensure_core_agents(db, org)
    now = now_ts()
    # If setting as default, unset other defaults first
    if inp.is_default:
        db.execute(text("UPDATE agents SET is_default=0 WHERE org_slug=:org"), {"org": org})
    a = Agent(
        id=new_id(),
        org_slug=org,
        name=inp.name.strip(),
        description=inp.description,
        system_prompt=inp.system_prompt,
        model=inp.model,
        embedding_model=inp.embedding_model,
        temperature=str(inp.temperature) if inp.temperature is not None else None,
        rag_enabled=bool(inp.rag_enabled),
        rag_top_k=inp.rag_top_k,
        is_default=bool(inp.is_default),
        created_at=now,
        updated_at=now,
    )
    db.add(a)
    db.commit()
    return {"id": a.id}

@app.put("/api/admin/agents/{agent_id}")
def admin_update_agent(agent_id: str, inp: AgentIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    a = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Agent not found")
    # If setting as default, unset other defaults first
    if inp.is_default and not a.is_default:
        db.execute(text("UPDATE agents SET is_default=0 WHERE org_slug=:org"), {"org": org})
    a.name = inp.name.strip()
    a.description = inp.description
    a.system_prompt = inp.system_prompt
    a.model = inp.model
    a.embedding_model = inp.embedding_model
    a.temperature = str(inp.temperature) if inp.temperature is not None else None
    a.rag_enabled = bool(inp.rag_enabled)
    a.rag_top_k = inp.rag_top_k
    a.is_default = bool(inp.is_default)
    a.updated_at = now_ts()
    db.add(a)
    db.commit()
    return {"ok": True}

@app.delete("/api/admin/agents/{agent_id}")
def admin_delete_agent(agent_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    a = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Agent not found")
    db.execute(text("DELETE FROM agent_knowledge WHERE org_slug=:org AND agent_id=:aid"), {"org": org, "aid": agent_id})
    db.delete(a)
    db.commit()
    return {"ok": True}

@app.get("/api/admin/agents/{agent_id}/knowledge")
def admin_agent_knowledge(agent_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(AgentKnowledge).where(AgentKnowledge.org_slug == org, AgentKnowledge.agent_id == agent_id).order_by(AgentKnowledge.created_at.desc())).scalars().all()
    return [{"id": r.id, "file_id": r.file_id, "enabled": r.enabled, "created_at": r.created_at} for r in rows]

@app.post("/api/admin/agents/{agent_id}/knowledge")
def admin_add_agent_knowledge(agent_id: str, inp: AgentLinkIn, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    # ensure agent exists
    a = db.execute(select(Agent).where(Agent.org_slug == org, Agent.id == agent_id)).scalar_one_or_none()
    if not a:
        raise HTTPException(status_code=404, detail="Agent not found")
    # upsert
    existing = db.execute(select(AgentKnowledge).where(AgentKnowledge.org_slug == org, AgentKnowledge.agent_id == agent_id, AgentKnowledge.file_id == inp.file_id)).scalar_one_or_none()
    if existing:
        existing.enabled = bool(inp.enabled)
        db.add(existing)
        db.commit()
        return {"id": existing.id}
    r = AgentKnowledge(id=new_id(), org_slug=org, agent_id=agent_id, file_id=inp.file_id, enabled=bool(inp.enabled), created_at=now_ts())
    db.add(r)
    db.commit()
    return {"id": r.id}

@app.delete("/api/admin/agents/{agent_id}/knowledge/{link_id}")
def admin_remove_agent_knowledge(agent_id: str, link_id: str, _admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    r = db.execute(select(AgentKnowledge).where(AgentKnowledge.org_slug == org, AgentKnowledge.agent_id == agent_id, AgentKnowledge.id == link_id)).scalar_one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Link not found")
    db.delete(r)
    db.commit()
    return {"ok": True}
@app.get("/api/admin/pending_users")
def admin_pending_users(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    org = get_org(x_org_slug)
    rows = db.execute(select(User).where(User.org_slug == org, User.approved_at == None).order_by(User.created_at.desc()).limit(500)).scalars().all()
    return [{"id": u.id, "org_slug": u.org_slug, "name": u.name, "email": u.email, "role": u.role, "created_at": u.created_at} for u in rows]


@app.get("/api/admin/approvals/meta")
def admin_approvals_meta(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None)):
    org = get_org(x_org_slug)
    return {"ok": True, "org_slug": org}

@app.get("/api/admin/approvals")
def admin_approvals(_admin=Depends(require_admin_access), x_org_slug: Optional[str] = Header(default=None), db: Session = Depends(get_db)):
    # Backwards-compatible alias
    return admin_pending_users(_admin=_admin, x_org_slug=x_org_slug, db=db)

