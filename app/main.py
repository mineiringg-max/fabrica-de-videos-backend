"""
API principal — login, cadastro e geração de vídeos em lote.
"""
import os
import shutil
import threading
import uuid
import zipfile
import tempfile
from pathlib import Path
from datetime import datetime, timezone

from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, status, Request
from fastapi.security import OAuth2PasswordBearer
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles  # mantido apenas se precisar servir algo publico no futuro
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel

from app.database import init_db, get_db, User, Job, Template
from app.auth import hash_senha, verificar_senha, criar_token, decodificar_token
from app.render_engine import processar_job_completo, gerar_legenda_social

STORAGE_DIR = Path(__file__).parent.parent / "storage"
STORAGE_DIR.mkdir(exist_ok=True)

LIMITE_VIDEOS_MES = int(os.environ.get("LIMITE_VIDEOS_MES", "100"))

# Trava o cadastro: só quem souber essa chave consegue criar um login novo.
# Sem ela configurada no Railway, o cadastro fica bloqueado por padrão —
# assim ninguém entra "por acidente" caso você esqueça de configurar.
CADASTRO_SECRET = os.environ.get("CADASTRO_SECRET", "")

# Limita quantos vídeos são renderizados (ffmpeg) AO MESMO TEMPO no servidor.
# Sem isso, muitos clientes gerando lote junto podem derrubar um plano
# barato do Railway (CPU/memória compartilhada). Jobs além do limite ficam
# esperando a vez (aparecem como "pendente" até a renderização começar de
# fato). Ajustável via variável de ambiente conforme o plano do servidor.
MAX_RENDERS_SIMULTANEOS = int(os.environ.get("MAX_RENDERS_SIMULTANEOS", "2"))
semaforo_renders = threading.Semaphore(MAX_RENDERS_SIMULTANEOS)

app = FastAPI(title="Fábrica de Vídeos — API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # em produção, restrinja ao domínio do seu frontend
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")

# Controle simples de tentativas de login por IP (proteção contra força bruta)
tentativas_login: dict[str, list[float]] = {}
LIMITE_TENTATIVAS = 8
JANELA_SEGUNDOS = 300  # 5 minutos


def verificar_limite_tentativas(ip: str):
    import time
    agora = time.time()
    historico = tentativas_login.get(ip, [])
    historico = [t for t in historico if agora - t < JANELA_SEGUNDOS]
    tentativas_login[ip] = historico
    if len(historico) >= LIMITE_TENTATIVAS:
        raise HTTPException(status_code=429, detail="Muitas tentativas. Aguarde alguns minutos e tente de novo.")


def registrar_tentativa(ip: str):
    import time
    tentativas_login.setdefault(ip, []).append(time.time())


def sanitizar_nome_arquivo(nome: str) -> str:
    """Remove caracteres perigosos do nome do arquivo (proteção contra path traversal)."""
    import re
    nome_limpo = os.path.basename(nome)  # remove qualquer caminho de pasta embutido
    nome_limpo = re.sub(r"[^a-zA-Z0-9._-]", "_", nome_limpo)
    return nome_limpo[:200] or "arquivo"


def mes_atual_str() -> str:
    agora = datetime.now(timezone.utc)
    return f"{agora.year:04d}-{agora.month:02d}"


def verificar_e_reservar_cota(user: User, db: Session, quantidade: int):
    """
    Verifica se o usuário ainda tem cota disponível esse mês e já reserva
    (incrementa) o uso, pra evitar passar do limite gerando vários lotes rápido.
    """
    mes = mes_atual_str()
    if user.mes_referencia != mes:
        user.videos_mes_atual = 0
        user.mes_referencia = mes

    if user.videos_mes_atual + quantidade > LIMITE_VIDEOS_MES:
        db.commit()
        restante = max(LIMITE_VIDEOS_MES - user.videos_mes_atual, 0)
        raise HTTPException(
            status_code=403,
            detail=f"Limite mensal de {LIMITE_VIDEOS_MES} vídeos atingido. Restam {restante} esse mês.",
        )

    user.videos_mes_atual += quantidade
    db.commit()


@app.on_event("startup")
def startup():
    init_db()
    # Se o servidor reiniciou (deploy, crash, restart do Railway) no meio
    # de um processamento, o job ficava preso em "processando" pra sempre
    # — e o retry só funciona pra status "erro". Aqui a gente destrava
    # esses jobs órfãos, marcando como erro (retryable) com um motivo claro.
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        presos = db.query(Job).filter(Job.status == "processando").all()
        for j in presos:
            j.status = "erro"
            j.erro_msg = "Processamento interrompido por reinício do servidor. Clique em 'tentar de novo'."
        if presos:
            db.commit()
            print(f"[STARTUP] {len(presos)} job(s) presos em 'processando' foram destravados", flush=True)
    finally:
        db.close()


# ============================================================
# Esquemas
# ============================================================

class CadastroInput(BaseModel):
    email: str
    senha: str
    chave_admin: str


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


def usuario_atual_via_link(token: str, db: Session = Depends(get_db)) -> User:
    """
    Variante para links clicáveis (<a href>), que não conseguem mandar
    cabeçalho de autenticação — o token vem como parâmetro da própria URL.
    """
    payload = decodificar_token(token)
    if payload is None:
        raise HTTPException(status_code=401, detail="Token inválido ou expirado")
    user = db.query(User).filter(User.id == payload.get("sub")).first()
    if user is None:
        raise HTTPException(status_code=401, detail="Usuário não encontrado")
    return user


@app.post("/cadastro")
def cadastro(dados: CadastroInput, db: Session = Depends(get_db)):
    # Cadastro fechado: só passa quem souber a chave secreta configurada
    # no Railway (CADASTRO_SECRET). Se a variável não estiver configurada,
    # bloqueia por padrão — evita cadastro aberto por esquecimento.
    if not CADASTRO_SECRET or dados.chave_admin != CADASTRO_SECRET:
        raise HTTPException(status_code=403, detail="Cadastro não autorizado")
    if len(dados.senha) < 6:
        raise HTTPException(status_code=400, detail="A senha precisa ter no mínimo 6 caracteres")
    existe = db.query(User).filter(User.email == dados.email).first()
    if existe:
        raise HTTPException(status_code=400, detail="E-mail já cadastrado")
    novo = User(email=dados.email, hashed_password=hash_senha(dados.senha))
    db.add(novo)
    db.commit()
    db.refresh(novo)
    return {"mensagem": "Cadastro realizado com sucesso", "user_id": novo.id}


@app.post("/login")
def login(dados: LoginInput, request: Request, db: Session = Depends(get_db)):
    ip = request.client.host if request.client else "desconhecido"
    verificar_limite_tentativas(ip)

    user = db.query(User).filter(User.email == dados.email).first()
    if not user or not verificar_senha(dados.senha, user.hashed_password):
        registrar_tentativa(ip)
        raise HTTPException(status_code=401, detail="E-mail ou senha incorretos")
    token = criar_token({"sub": str(user.id), "email": user.email})
    return {"access_token": token, "token_type": "bearer"}


# ============================================================
# Templates salvos (reutilizáveis, sem precisar reenviar o PNG toda vez)
# ============================================================

@app.post("/templates")
def salvar_template(
    nome: str = Form(...),
    arquivo: UploadFile = File(...),
    user: User = Depends(usuario_atual),
    db: Session = Depends(get_db),
):
    pasta = STORAGE_DIR / f"templates_{user.id}"
    pasta.mkdir(exist_ok=True)
    nome_arquivo = f"{uuid.uuid4().hex[:8]}_{sanitizar_nome_arquivo(arquivo.filename)}"
    caminho = pasta / nome_arquivo
    with open(caminho, "wb") as f:
        shutil.copyfileobj(arquivo.file, f)

    novo = Template(user_id=user.id, nome=nome[:100], caminho_arquivo=str(caminho))
    db.add(novo)
    db.commit()
    db.refresh(novo)
    return {"id": novo.id, "nome": novo.nome}


@app.get("/templates")
def listar_templates(user: User = Depends(usuario_atual), db: Session = Depends(get_db)):
    templates = db.query(Template).filter(Template.user_id == user.id).order_by(Template.created_at.desc()).all()
    return [{"id": t.id, "nome": t.nome, "preview": f"/templates/{t.id}/preview"} for t in templates]


@app.get("/templates/{template_id}/preview")
def preview_template(template_id: int, token: str, db: Session = Depends(get_db)):
    user = usuario_atual_via_link(token, db)
    template = db.query(Template).filter(Template.id == template_id, Template.user_id == user.id).first()
    if not template or not Path(template.caminho_arquivo).exists():
        raise HTTPException(status_code=404, detail="Template não encontrado")
    return FileResponse(template.caminho_arquivo, media_type="image/png")


@app.delete("/templates/{template_id}")
def apagar_template(template_id: int, user: User = Depends(usuario_atual), db: Session = Depends(get_db)):
    template = db.query(Template).filter(Template.id == template_id, Template.user_id == user.id).first()
    if not template:
        raise HTTPException(status_code=404, detail="Template não encontrado")
    Path(template.caminho_arquivo).unlink(missing_ok=True)
    db.delete(template)
    db.commit()
    return {"mensagem": "Template removido"}


@app.get("/usuario/uso")
def uso_do_usuario(user: User = Depends(usuario_atual), db: Session = Depends(get_db)):
    mes = mes_atual_str()
    usados = user.videos_mes_atual if user.mes_referencia == mes else 0
    return {"usados": usados, "limite": LIMITE_VIDEOS_MES, "restante": max(LIMITE_VIDEOS_MES - usados, 0)}


# ============================================================
# Jobs de geração de vídeo
# ============================================================

def executar_job_em_background(job_id: int, texto: str, overlay_path: Path,
                                 clipe_path: Path, resolucao: str,
                                 modo_enquadramento: str, usar_legenda: bool, motor_voz: str,
                                 genero_voz: str = "masculina",
                                 pos_x: float = 0.0, pos_y: float = 0.0, pos_w: float = 1.0, pos_h: float = 1.0):
    """Roda o pipeline pesado numa thread separada, sem travar a API."""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        with semaforo_renders:
            job = db.query(Job).filter(Job.id == job_id).first()
            job.status = "processando"
            db.commit()

            pasta_trabalho = STORAGE_DIR / f"job_{job_id}_work"
            saida_final = STORAGE_DIR / f"job_{job_id}_final.mp4"

            try:
                ok, erro, motor_usado = processar_job_completo(texto, overlay_path, clipe_path,
                                                   pasta_trabalho, saida_final, resolucao,
                                                   modo_enquadramento, usar_legenda, motor_voz, genero_voz,
                                                   pos_x, pos_y, pos_w, pos_h)
            except Exception as e:
                # Garante que QUALQUER falha (não só erro de ffmpeg) marca o job
                # como erro — sem isso, uma exceção deixaria o job preso em
                # "processando" pra sempre, impossibilitando o retry.
                ok, erro, motor_usado = False, f"Exceção durante o processamento: {e}", None

            job = db.query(Job).filter(Job.id == job_id).first()
            if ok:
                job.status = "concluido"
                job.output_path = f"job_{job_id}_final.mp4"
                job.motor_voz_usado = motor_usado
            else:
                job.status = "erro"
                job.erro_msg = str(erro)[-4000:]
            db.commit()
    finally:
        db.close()


@app.post("/jobs/lote")
def criar_lote(
    texto_narracao: str = Form(...),
    clipes: list[UploadFile] = File(...),
    overlay: UploadFile = File(None),
    template_id: int = Form(None),
    resolucao: str = Form("1080x1920"),
    modo_enquadramento: str = Form("cortar"),
    usar_legenda: bool = Form(True),
    motor_voz: str = Form("auto"),
    genero_voz: str = Form("masculina"),
    pos_x: float = Form(0.0),
    pos_y: float = Form(0.0),
    pos_w: float = Form(1.0),
    pos_h: float = Form(1.0),
    user: User = Depends(usuario_atual),
    db: Session = Depends(get_db),
):
    """Cria um job por clipe enviado, todos usando o mesmo template/texto/config."""
    if not overlay and not template_id:
        raise HTTPException(status_code=400, detail="Envie um template novo ou escolha um template salvo")

    verificar_e_reservar_cota(user, db, len(clipes))

    lote_id = str(uuid.uuid4())[:8]

    if template_id:
        template = db.query(Template).filter(Template.id == template_id, Template.user_id == user.id).first()
        if not template or not Path(template.caminho_arquivo).exists():
            raise HTTPException(status_code=404, detail="Template salvo não encontrado")
        overlay_path = Path(template.caminho_arquivo)
    else:
        pasta_overlay = STORAGE_DIR / f"lote_overlay_{user.id}_{lote_id}"
        pasta_overlay.mkdir(exist_ok=True)
        overlay_path = pasta_overlay / f"overlay_{sanitizar_nome_arquivo(overlay.filename)}"
        with open(overlay_path, "wb") as f:
            shutil.copyfileobj(overlay.file, f)

    job_ids = []
    for clipe in clipes:
        novo_job = Job(
            user_id=user.id,
            lote_id=lote_id,
            status="pendente",
            narracao_texto=texto_narracao,
            clip_source=sanitizar_nome_arquivo(clipe.filename),
            resolucao=resolucao,
            modo_enquadramento=modo_enquadramento,
            usar_legenda="true" if usar_legenda else "false",
            motor_voz=motor_voz,
            genero_voz=genero_voz,
            pos_x=pos_x,
            pos_y=pos_y,
            pos_w=pos_w,
            pos_h=pos_h,
            legenda_social=gerar_legenda_social(texto_narracao),
        )
        db.add(novo_job)
        db.commit()
        db.refresh(novo_job)

        pasta_uploads = STORAGE_DIR / f"job_{novo_job.id}_uploads"
        pasta_uploads.mkdir(exist_ok=True)

        clipe_path = pasta_uploads / f"clipe_{sanitizar_nome_arquivo(clipe.filename)}"
        with open(clipe_path, "wb") as f:
            shutil.copyfileobj(clipe.file, f)

        novo_job.overlay_path = str(overlay_path)
        novo_job.clip_path = str(clipe_path)
        db.commit()

        thread = threading.Thread(
            target=executar_job_em_background,
            args=(novo_job.id, texto_narracao, overlay_path, clipe_path, resolucao,
                  modo_enquadramento, usar_legenda, motor_voz, genero_voz, pos_x, pos_y, pos_w, pos_h),
            daemon=True,
        )
        thread.start()
        job_ids.append(novo_job.id)

    return {"job_ids": job_ids, "lote_id": lote_id, "total": len(job_ids)}


@app.post("/jobs")
def criar_job(
    texto_narracao: str = Form(...),
    clipe: UploadFile = File(...),
    overlay: UploadFile = File(None),
    template_id: int = Form(None),
    resolucao: str = Form("1080x1920"),
    modo_enquadramento: str = Form("cortar"),
    usar_legenda: bool = Form(True),
    motor_voz: str = Form("auto"),
    genero_voz: str = Form("masculina"),
    pos_x: float = Form(0.0),
    pos_y: float = Form(0.0),
    pos_w: float = Form(1.0),
    pos_h: float = Form(1.0),
    user: User = Depends(usuario_atual),
    db: Session = Depends(get_db),
):
    if not overlay and not template_id:
        raise HTTPException(status_code=400, detail="Envie um template novo ou escolha um template salvo")

    verificar_e_reservar_cota(user, db, 1)

    novo_job = Job(
        user_id=user.id,
        lote_id=None,
        status="pendente",
        narracao_texto=texto_narracao,
        clip_source=sanitizar_nome_arquivo(clipe.filename),
        resolucao=resolucao,
        modo_enquadramento=modo_enquadramento,
        usar_legenda="true" if usar_legenda else "false",
        motor_voz=motor_voz,
        genero_voz=genero_voz,
        pos_x=pos_x,
        pos_y=pos_y,
        pos_w=pos_w,
        pos_h=pos_h,
        legenda_social=gerar_legenda_social(texto_narracao),
    )
    db.add(novo_job)
    db.commit()
    db.refresh(novo_job)

    pasta_uploads = STORAGE_DIR / f"job_{novo_job.id}_uploads"
    pasta_uploads.mkdir(exist_ok=True)

    if template_id:
        template = db.query(Template).filter(Template.id == template_id, Template.user_id == user.id).first()
        if not template or not Path(template.caminho_arquivo).exists():
            raise HTTPException(status_code=404, detail="Template salvo não encontrado")
        overlay_path = Path(template.caminho_arquivo)
    else:
        overlay_path = pasta_uploads / f"overlay_{sanitizar_nome_arquivo(overlay.filename)}"
        with open(overlay_path, "wb") as f:
            shutil.copyfileobj(overlay.file, f)

    clipe_path = pasta_uploads / f"clipe_{sanitizar_nome_arquivo(clipe.filename)}"
    with open(clipe_path, "wb") as f:
        shutil.copyfileobj(clipe.file, f)

    novo_job.overlay_path = str(overlay_path)
    novo_job.clip_path = str(clipe_path)
    db.commit()

    thread = threading.Thread(
        target=executar_job_em_background,
        args=(novo_job.id, texto_narracao, overlay_path, clipe_path, resolucao,
              modo_enquadramento, usar_legenda, motor_voz, genero_voz, pos_x, pos_y, pos_w, pos_h),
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
            "output_path": f"/jobs/{j.id}/download" if j.output_path else None,
            "motor_voz_usado": j.motor_voz_usado,
            "erro_msg": j.erro_msg,
            "legenda_social": j.legenda_social,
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
        "output_path": f"/jobs/{job.id}/download" if job.output_path else None,
        "erro_msg": job.erro_msg,
    }


@app.get("/jobs/{job_id}/download")
def baixar_video(job_id: int, token: str, db: Session = Depends(get_db)):
    """
    Download autenticado via token na própria URL (necessário porque
    um link clicável não consegue enviar cabeçalho Authorization).
    Só o dono do vídeo consegue baixar.
    """
    user = usuario_atual_via_link(token, db)

    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if not job or not job.output_path:
        raise HTTPException(status_code=404, detail="Vídeo não encontrado")

    caminho_arquivo = STORAGE_DIR / job.output_path
    if not caminho_arquivo.exists():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado no servidor")

    return FileResponse(caminho_arquivo, media_type="video/mp4", filename=f"mineirin_{job_id}.mp4")


@app.post("/jobs/{job_id}/retry")
def tentar_novamente(job_id: int, user: User = Depends(usuario_atual), db: Session = Depends(get_db)):
    """Reprocessa um job que deu erro, usando os mesmos arquivos e configurações originais."""
    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job não encontrado")
    if job.status not in ("erro",):
        raise HTTPException(status_code=400, detail="Só é possível reprocessar jobs com erro")
    if not job.clip_path or not Path(job.clip_path).exists():
        raise HTTPException(status_code=400, detail="Arquivo original não está mais disponível pra reprocessar")

    job.status = "pendente"
    job.erro_msg = None
    db.commit()

    thread = threading.Thread(
        target=executar_job_em_background,
        args=(job.id, job.narracao_texto, Path(job.overlay_path), Path(job.clip_path), job.resolucao,
              job.modo_enquadramento, job.usar_legenda == "true", job.motor_voz, job.genero_voz,
              job.pos_x, job.pos_y, job.pos_w, job.pos_h),
        daemon=True,
    )
    thread.start()

    return {"mensagem": "Reprocessando", "job_id": job.id}


@app.get("/jobs/lote/{lote_id}/download-zip")
def baixar_lote_zip(lote_id: str, token: str, db: Session = Depends(get_db)):
    """Baixa todos os vídeos concluídos de um lote, compactados em um único .zip."""
    user = usuario_atual_via_link(token, db)

    jobs = db.query(Job).filter(
        Job.lote_id == lote_id, Job.user_id == user.id, Job.status == "concluido"
    ).all()
    if not jobs:
        raise HTTPException(status_code=404, detail="Nenhum vídeo concluído nesse lote")

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
        for job in jobs:
            caminho = STORAGE_DIR / job.output_path
            if caminho.exists():
                zf.write(caminho, arcname=f"mineirin_{job.id}.mp4")

    return FileResponse(tmp.name, media_type="application/zip", filename=f"lote_{lote_id}.zip")


@app.get("/diagnostico/voz")
def diagnostico_voz(user: User = Depends(usuario_atual)):
    """
    Confirma se o servidor está enxergando as variáveis da ElevenLabs,
    sem expor os valores — só pra descartar erro de configuração.
    """
    from app.render_engine import ELEVENLABS_API_KEY, ELEVENLABS_VOICE_ID_MASC, ELEVENLABS_VOICE_ID_FEM
    return {
        "chave_configurada": bool(ELEVENLABS_API_KEY),
        "voice_masculina_configurada": bool(ELEVENLABS_VOICE_ID_MASC),
        "voice_feminina_configurada": bool(ELEVENLABS_VOICE_ID_FEM),
        "tamanho_chave": len(ELEVENLABS_API_KEY) if ELEVENLABS_API_KEY else 0,
    }


@app.get("/")
def raiz():
    return {"status": "ok", "servico": "Fábrica de Vídeos API"}
