FROM python:3.12-slim

# ffmpeg e espeak-ng são obrigatórios — é o motor de vídeo e voz
RUN apt-get update && apt-get install -y \
    ffmpeg \
    espeak-ng \
    fontconfig \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
