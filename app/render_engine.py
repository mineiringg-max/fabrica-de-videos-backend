"""
Motor de renderização — narração, legenda sincronizada e composição final.
"""
import subprocess
import re
from pathlib import Path


def gerar_narracao_offline(texto: str, saida_wav: Path):
    """Gera narração via espeak-ng (offline, sem custo)."""
    cmd = ["espeak-ng", "-v", "pt-br", "-s", "150", texto, "-w", str(saida_wav)]
    subprocess.run(cmd, check=True, capture_output=True)


def duracao_arquivo(caminho: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0", str(caminho),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def dividir_em_palavras(texto: str):
    """Quebra o texto em palavras, mantendo pontuação junto pra timing natural."""
    return [p for p in re.split(r"\s+", texto.strip()) if p]


def gerar_timestamps_proporcionais(texto: str, duracao_total: float):
    """
    Calcula o tempo estimado de cada palavra proporcionalmente ao seu
    tamanho (em caracteres), distribuído dentro da duração real do áudio.
    Funciona bem porque a narração é gerada por nós a partir do mesmo texto,
    então sabemos exatamente o que está sendo falado.
    """
    palavras = dividir_em_palavras(texto)
    if not palavras:
        return []

    pesos = [max(len(p), 2) for p in palavras]  # peso mínimo evita palavra de duração ~0
    peso_total = sum(pesos)

    timestamps = []
    tempo_atual = 0.0
    for palavra, peso in zip(palavras, pesos):
        dur = (peso / peso_total) * duracao_total
        timestamps.append({
            "palavra": palavra,
            "inicio": round(tempo_atual, 3),
            "fim": round(tempo_atual + dur, 3),
        })
        tempo_atual += dur

    return timestamps


def agrupar_em_blocos(timestamps, palavras_por_bloco=3):
    """Agrupa palavras em blocos curtos (estilo legenda de Shorts/TikTok)."""
    blocos = []
    for i in range(0, len(timestamps), palavras_por_bloco):
        grupo = timestamps[i:i + palavras_por_bloco]
        blocos.append({
            "texto": " ".join(w["palavra"] for w in grupo),
            "inicio": grupo[0]["inicio"],
            "fim": grupo[-1]["fim"],
        })
    return blocos


def formatar_srt_timestamp(segundos: float) -> str:
    h = int(segundos // 3600)
    m = int((segundos % 3600) // 60)
    s = int(segundos % 60)
    ms = int((segundos - int(segundos)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def gerar_arquivo_srt(blocos, saida_srt: Path):
    linhas = []
    for i, bloco in enumerate(blocos, 1):
        linhas.append(str(i))
        linhas.append(f"{formatar_srt_timestamp(bloco['inicio'])} --> {formatar_srt_timestamp(bloco['fim'])}")
        linhas.append(bloco["texto"])
        linhas.append("")
    saida_srt.write_text("\n".join(linhas), encoding="utf-8")


def compor_video_final(clipe_path: Path, overlay_path: Path, audio_path: Path,
                        legenda_srt: Path, saida_path: Path, resolucao="1080x1920"):
    """Junta clipe + overlay + narração + legenda queimada no vídeo final."""
    largura, altura = resolucao.split("x")
    dur_audio = duracao_arquivo(audio_path)

    # Estilo da legenda: fonte grande, contorno preto, centralizada, estilo Shorts/TikTok
    estilo_legenda = (
        "FontName=Arial,FontSize=14,Bold=1,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,"
        "Alignment=2,MarginV=120"
    )

    srt_escapado = str(legenda_srt).replace(":", "\\:").replace("'", "\\'")

    filtro = (
        f"[0:v]scale={largura}:{altura}:force_original_aspect_ratio=increase,"
        f"crop={largura}:{altura}[bg];"
        f"[bg][1:v]overlay=0:0[ov];"
        f"[ov]subtitles='{srt_escapado}':force_style='{estilo_legenda}'[v]"
    )

    cmd = [
        "ffmpeg", "-y",
        "-stream_loop", "-1", "-i", str(clipe_path),
        "-i", str(overlay_path),
        "-i", str(audio_path),
        "-filter_complex", filtro,
        "-map", "[v]", "-map", "2:a",
        "-t", str(dur_audio),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-threads", "1",
        "-c:a", "aac", "-b:a", "128k",
        "-pix_fmt", "yuv420p",
        str(saida_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    saida_erro = f"[return code: {result.returncode}]\n{result.stderr}"
    return result.returncode == 0, saida_erro


def processar_job_completo(texto_narracao: str, overlay_path: Path, clipe_path: Path,
                            pasta_trabalho: Path, saida_final: Path, resolucao="1080x1920"):
    """Pipeline completo: narração -> timestamps -> legenda -> composição final."""
    pasta_trabalho.mkdir(parents=True, exist_ok=True)

    audio_path = pasta_trabalho / "narracao.wav"
    gerar_narracao_offline(texto_narracao, audio_path)

    duracao = duracao_arquivo(audio_path)
    timestamps = gerar_timestamps_proporcionais(texto_narracao, duracao)
    blocos = agrupar_em_blocos(timestamps, palavras_por_bloco=3)

    srt_path = pasta_trabalho / "legenda.srt"
    gerar_arquivo_srt(blocos, srt_path)

    ok, erro = compor_video_final(clipe_path, overlay_path, audio_path, srt_path, saida_final, resolucao)
    return ok, erro
