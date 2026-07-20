"""
API principal — login, cadastro e geração de vídeos em lote.
"""
import os
import shutil
import threading
import uuid
from pathlib import Path
from datetime import datetime, timezone

from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, status
from fastapi.security import OAuth2PasswordBearer
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from pydantic import BaseModel

from app.database import init_db, get_db, User, Job
from app.auth import hash_senha, verificar_senha, criar_token, decodificar_token
from app.render_engine import processar_job_completo

STORAGE_DIR = Path(__file__).parent.parent / "storage"
STORAGE_DIR.mkdir(exist_ok=True)

app = FastAPI(title="Fábrica de Vídeos — API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # em produção, restrinja ao domínio do seu frontend
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/arquivos", StaticFiles(directory=str(STORAGE_DIR)), name="arquivos")

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")


@app.on_event("startup")
def startup():
    init_db()


# ============================================================
# Esquemas
# ============================================================

class CadastroInput(BaseModel):
    email: str
    senha: str


class LoginInput(BaseModel):
    email: str
    senha: str


# ============================================================
# Autenticação
# ============================================================

def usuario_atual(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    payload = decodificar_token(token)
    if payload is None:
        raise HTTPException(status_code=401, detail="Token inválido ou expirado")
    user = db.query(User).filter(User.id == payload.get("sub")).first()
    if user is None:
        raise HTTPException(status_code=401, detail="Usuário não encontrado")
    return user


@app.post("/cadastro")
def cadastro(dados: CadastroInput, db: Session = Depends(get_db)):
    existe = db.query(User).filter(User.email == dados.email).first()
    if existe:
        raise HTTPException(status_code=400, detail="E-mail já cadastrado")
    novo = User(email=dados.email, hashed_password=hash_senha(dados.senha))
    db.add(novo)
    db.commit()
    db.refresh(novo)
    return {"mensagem": "Cadastro realizado com sucesso", "user_id": novo.id}


@app.post("/login")
def login(dados: LoginInput, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == dados.email).first()
    if not user or not verificar_senha(dados.senha, user.hashed_password):
        raise HTTPException(status_code=401, detail="E-mail ou senha incorretos")
    token = criar_token({"sub": str(user.id), "email": user.email})
    return {"access_token": token, "token_type": "bearer"}


# ============================================================
# Jobs de geração de vídeo
# ============================================================

def executar_job_em_background(job_id: int, texto: str, overlay_path: Path,
                                 clipe_path: Path, resolucao: str,
                                 modo_enquadramento: str, usar_legenda: bool, motor_voz: str):
    """Roda o pipeline pesado numa thread separada, sem travar a API."""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        job.status = "processando"
        db.commit()

        pasta_trabalho = STORAGE_DIR / f"job_{job_id}_work"
        saida_final = STORAGE_DIR / f"job_{job_id}_final.mp4"

        ok, erro = processar_job_completo(texto, overlay_path, clipe_path,
                                           pasta_trabalho, saida_final, resolucao,
                                           modo_enquadramento, usar_legenda, motor_voz)

        job = db.query(Job).filter(Job.id == job_id).first()
        if ok:
            job.status = "concluido"
            job.output_path = f"job_{job_id}_final.mp4"
        else:
            job.status = "erro"
            job.erro_msg = str(erro)[-4000:]
        db.commit()
    finally:
        db.close()


@app.post("/jobs/lote")
def criar_lote(
    texto_narracao: str = Form(...),
    overlay: UploadFile = File(...),
    clipes: list[UploadFile] = File(...),
    resolucao: str = Form("1080x1920"),
    modo_enquadramento: str = Form("cortar"),
    usar_legenda: bool = Form(True),
    motor_voz: str = Form("auto"),
    user: User = Depends(usuario_atual),
    db: Session = Depends(get_db),
):
    """Cria um job por clipe enviado, todos usando o mesmo template/texto/config."""
    lote_id = str(uuid.uuid4())[:8]

    pasta_overlay = STORAGE_DIR / f"lote_overlay_{user.id}_{lote_id}"
    pasta_overlay.mkdir(exist_ok=True)
    overlay_path = pasta_overlay / f"overlay_{overlay.filename}"
    with open(overlay_path, "wb") as f:
        shutil.copyfileobj(overlay.file, f)

    job_ids = []
    for clipe in clipes:
        novo_job = Job(
            user_id=user.id,
            lote_id=lote_id,
            status="pendente",
            narracao_texto=texto_narracao,
            clip_source=clipe.filename,
        )
        db.add(novo_job)
        db.commit()
        db.refresh(novo_job)

        pasta_uploads = STORAGE_DIR / f"job_{novo_job.id}_uploads"
        pasta_uploads.mkdir(exist_ok=True)

        clipe_path = pasta_uploads / f"clipe_{clipe.filename}"
        with open(clipe_path, "wb") as f:
            shutil.copyfileobj(clipe.file, f)

        novo_job.overlay_path = str(overlay_path)
        db.commit()

        thread = threading.Thread(
            target=executar_job_em_background,
            args=(novo_job.id, texto_narracao, overlay_path, clipe_path, resolucao,
                  modo_enquadramento, usar_legenda, motor_voz),
            daemon=True,
        )
        thread.start()
        job_ids.append(novo_job.id)

    return {"job_ids": job_ids, "lote_id": lote_id, "total": len(job_ids)}


@app.post("/jobs")
def criar_job(
    texto_narracao: str = Form(...),
    overlay: UploadFile = File(...),
    clipe: UploadFile = File(...),
    resolucao: str = Form("1080x1920"),
    modo_enquadramento: str = Form("cortar"),
    usar_legenda: bool = Form(True),
    motor_voz: str = Form("auto"),
    user: User = Depends(usuario_atual),
    db: Session = Depends(get_db),
):
    novo_job = Job(
        user_id=user.id,
        lote_id=None,
        status="pendente",
        narracao_texto=texto_narracao,
        clip_source=clipe.filename,
    )
    db.add(novo_job)
    db.commit()
    db.refresh(novo_job)

    # Salva os arquivos enviados
    pasta_uploads = STORAGE_DIR / f"job_{novo_job.id}_uploads"
    pasta_uploads.mkdir(exist_ok=True)

    overlay_path = pasta_uploads / f"overlay_{overlay.filename}"
    with open(overlay_path, "wb") as f:
        shutil.copyfileobj(overlay.file, f)

    clipe_path = pasta_uploads / f"clipe_{clipe.filename}"
    with open(clipe_path, "wb") as f:
        shutil.copyfileobj(clipe.file, f)

    novo_job.overlay_path = str(overlay_path)
    db.commit()

    # Dispara o processamento em segundo plano (não bloqueia a resposta)
    thread = threading.Thread(
        target=executar_job_em_background,
        args=(novo_job.id, texto_narracao, overlay_path, clipe_path, resolucao,
              modo_enquadramento, usar_legenda, motor_voz),
        daemon=True,
    )
    thread.start()

    return {"job_id": novo_job.id, "status": novo_job.status}


@app.get("/jobs")
def listar_jobs(user: User = Depends(usuario_atual), db: Session = Depends(get_db)):
    jobs = db.query(Job).filter(Job.user_id == user.id).order_by(Job.created_at.desc()).all()
    return [
        {
            "id": j.id,
            "lote_id": j.lote_id,
            "status": j.status,
            "narracao_texto": j.narracao_texto,
            "clip_source": j.clip_source,
            "output_path": f"/arquivos/{j.output_path}" if j.output_path else None,
            "erro_msg": j.erro_msg,
            "created_at": j.created_at.isoformat(),
        }
        for j in jobs
    ]


@app.get("/jobs/{job_id}")
def ver_job(job_id: int, user: User = Depends(usuario_atual), db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado")
    return {
        "id": job.id,
        "status": job.status,
        "output_path": f"/arquivos/{job.output_path}" if job.output_path else None,
        "erro_msg": job.erro_msg,
    }


@app.get("/")
def raiz():
    return {"status": "ok", "servico": "Fábrica de Vídeos API"}
