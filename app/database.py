"""
Banco de dados e modelos — usuários e jobs de geração de vídeo.
"""
from sqlalchemy import create_engine, Column, Integer, String, DateTime, Text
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
    output_path = Column(String, nullable=True)
    erro_msg = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


def init_db():
    Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
