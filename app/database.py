"""
Banco de dados e modelos — usuários e jobs de geração de vídeo.
"""
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Text, Float
from sqlalchemy.orm import declarative_base, sessionmaker
from datetime import datetime, timezone

DATABASE_URL = "sqlite:///./app.db"

engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    videos_mes_atual = Column(Integer, default=0)
    mes_referencia = Column(String, nullable=True)  # formato "2026-07", usado pra resetar a cota
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Template(Base):
    __tablename__ = "templates"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=False)
    nome = Column(String, nullable=False)
    caminho_arquivo = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Job(Base):
    __tablename__ = "jobs"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, nullable=False)
    lote_id = Column(String, index=True, nullable=True)
    status = Column(String, default="pendente")  # pendente, processando, concluido, erro
    narracao_texto = Column(Text, nullable=True)
    overlay_path = Column(String, nullable=True)
    clip_path = Column(String, nullable=True)  # caminho salvo do clipe original, usado no retry
    clip_source = Column(Text, nullable=True)  # nome do arquivo original
    resolucao = Column(String, default="1080x1920")
    modo_enquadramento = Column(String, default="cortar")
    usar_legenda = Column(String, default="true")  # guardado como texto simples
    motor_voz = Column(String, default="auto")
    motor_voz_usado = Column(String, nullable=True)  # o que realmente rodou (pode diferir do pedido, ex: fallback)
    genero_voz = Column(String, default="masculina")
    legenda_social = Column(Text, nullable=True)  # legenda + hashtags sugeridas pra colar no post
    # Posição/enquadramento do vídeo dentro do template (frações de 0 a 1).
    # Sem isso salvo, um "tentar de novo" não tinha como saber a posição
    # original e sempre voltava pra tela cheia (0,0,1,1).
    pos_x = Column(Float, default=0.0)
    pos_y = Column(Float, default=0.0)
    pos_w = Column(Float, default=1.0)
    pos_h = Column(Float, default=1.0)
    output_path = Column(String, nullable=True)
    erro_msg = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


def init_db():
    Base.metadata.create_all(bind=engine)
    _migrar_colunas_faltantes()


def _migrar_colunas_faltantes():
    """
    Base.metadata.create_all só cria tabelas que ainda não existem — ele
    NÃO adiciona colunas novas numa tabela que já existe. Como o banco de
    produção já tinha a tabela 'jobs' de antes, sem essa função as colunas
    pos_x/pos_y/pos_w/pos_h quebrariam o servidor ao tentar ler/gravar.
    Roda toda vez que o servidor sobe; é seguro rodar várias vezes — só
    adiciona a coluna se ela realmente ainda não existir.
    """
    from sqlalchemy import inspect, text

    inspetor = inspect(engine)
    if "jobs" not in inspetor.get_table_names():
        return  # tabela nem existe ainda, create_all acima já cuidou de tudo

    colunas_existentes = {col["name"] for col in inspetor.get_columns("jobs")}
    colunas_esperadas = {
        "pos_x": "FLOAT DEFAULT 0.0",
        "pos_y": "FLOAT DEFAULT 0.0",
        "pos_w": "FLOAT DEFAULT 1.0",
        "pos_h": "FLOAT DEFAULT 1.0",
        "legenda_social": "TEXT",
    }
    with engine.connect() as conn:
        for nome, tipo_sql in colunas_esperadas.items():
            if nome not in colunas_existentes:
                conn.execute(text(f"ALTER TABLE jobs ADD COLUMN {nome} {tipo_sql}"))
                conn.commit()
                print(f"[MIGRAÇÃO] coluna '{nome}' adicionada na tabela jobs", flush=True)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
