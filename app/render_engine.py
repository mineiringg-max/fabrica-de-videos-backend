"""
Motor de renderização — narração, legenda sincronizada e composição final.
"""
import os
import json
import subprocess
import re
import urllib.request
from pathlib import Path

ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID_MASC = os.environ.get("ELEVENLABS_VOICE_ID_MASC", "") or os.environ.get("ELEVENLABS_VOICE_ID", "")
ELEVENLABS_VOICE_ID_FEM = os.environ.get("ELEVENLABS_VOICE_ID_FEM", "")


def gerar_narracao_offline(texto: str, saida_wav: Path, genero: str = "masculina"):
    """Gera narração via espeak-ng (offline, sem custo, qualidade robótica)."""
    variante_voz = "pt-br+f3" if genero == "feminina" else "pt-br+m3"
    cmd = ["espeak-ng", "-v", variante_voz, "-s", "150", texto, "-w", str(saida_wav)]
    subprocess.run(cmd, check=True, capture_output=True)


def gerar_narracao_elevenlabs(texto: str, saida_mp3: Path, genero: str = "masculina"):
    """Gera narração via ElevenLabs (voz natural por IA)."""
    voice_id = ELEVENLABS_VOICE_ID_FEM if genero == "feminina" else ELEVENLABS_VOICE_ID_MASC
    if not ELEVENLABS_API_KEY or not voice_id:
        raise ValueError("ElevenLabs não configurada para esse gênero de voz")

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    payload = json.dumps({
        "text": texto,
        "model_id": "eleven_multilingual_v2",
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }).encode("utf-8")

    req = urllib.request.Request(
        url, data=payload, method="POST",
        headers={"xi-api-key": ELEVENLABS_API_KEY, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        with open(saida_mp3, "wb") as f:
            f.write(resp.read())


def gerar_narracao(texto: str, pasta_trabalho: Path, motor: str = "auto", genero: str = "masculina") -> Path:
    """
    Roteia pro motor de voz. 'auto' usa ElevenLabs se estiver configurada
    pro gênero pedido, senão cai pro offline automaticamente.
    """
    voice_id_disponivel = ELEVENLABS_VOICE_ID_FEM if genero == "feminina" else ELEVENLABS_VOICE_ID_MASC
    usar_elevenlabs = motor == "elevenlabs" or (motor == "auto" and ELEVENLABS_API_KEY and voice_id_disponivel)

    if usar_elevenlabs:
        saida = pasta_trabalho / "narracao.mp3"
        try:
            gerar_narracao_elevenlabs(texto, saida, genero)
            return saida
        except Exception:
            pass  # cai pro offline se a API falhar por qualquer motivo

    saida = pasta_trabalho / "narracao.wav"
    gerar_narracao_offline(texto, saida, genero)
    return saida


def duracao_arquivo(caminho: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0", str(caminho),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def montar_filtro_enquadramento(largura: str, altura: str, modo: str = "cortar") -> str:
    """
    Monta o trecho do filtro ffmpeg que resolve como o clipe (que pode ter
    qualquer proporção) se encaixa no formato vertical 1080x1920.

    Modos:
    - cortar: preenche a tela inteira, cortando as bordas que sobrarem (padrão)
    - blur: mostra o clipe inteiro, sem cortar, com o fundo desfocado preenchendo as sobras
    - preto: mostra o clipe inteiro sobre barras pretas
    - branco: mostra o clipe inteiro sobre barras brancas
    """
    if modo == "blur":
        return (
            f"[0:v]split=2[bg_src][fg_src];"
            f"[bg_src]scale={largura}:{altura}:force_original_aspect_ratio=increase,"
            f"crop={largura}:{altura},gblur=sigma=20[bg];"
            f"[fg_src]scale={largura}:{altura}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[bg]"
        )
    elif modo == "preto":
        return (
            f"[0:v]scale={largura}:{altura}:force_original_aspect_ratio=decrease,"
            f"pad={largura}:{altura}:(ow-iw)/2:(oh-ih)/2:color=black[bg]"
        )
    elif modo == "branco":
        return (
            f"[0:v]scale={largura}:{altura}:force_original_aspect_ratio=decrease,"
            f"pad={largura}:{altura}:(ow-iw)/2:(oh-ih)/2:color=white[bg]"
        )
    else:  # cortar (padrão)
        return (
            f"[0:v]scale={largura}:{altura}:force_original_aspect_ratio=increase,"
            f"crop={largura}:{altura}[bg]"
        )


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


FONTE_LEGENDA = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def compor_video_final(clipe_path: Path, overlay_path: Path, audio_path: Path,
                        legenda_srt: Path, saida_path: Path, resolucao="1080x1920",
                        modo_enquadramento="cortar", usar_legenda=True):
    """Junta clipe + overlay + narração + legenda (opcional) no vídeo final."""
    largura, altura = resolucao.split("x")
    dur_audio = duracao_arquivo(audio_path)
    dur_clipe = duracao_arquivo(clipe_path)

    filtro_bg = montar_filtro_enquadramento(largura, altura, modo_enquadramento)

    # Referenciar a fonte pelo arquivo direto evita a varredura lenta do
    # fontconfig no sistema inteiro toda vez que o vídeo é gerado.
    estilo_legenda = (
        f"FontName=DejaVu Sans,FontSize=14,Bold=1,PrimaryColour=&H00FFFFFF,"
        f"OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,"
        f"Alignment=2,MarginV=120"
    )

    if usar_legenda:
        srt_escapado = str(legenda_srt).replace(":", "\\:").replace("'", "\\'")
        filtro = (
            f"{filtro_bg};"
            f"[bg][1:v]overlay=0:0[ov];"
            f"[ov]subtitles='{srt_escapado}':fontsdir=/usr/share/fonts/truetype/dejavu:force_style='{estilo_legenda}'[v]"
        )
    else:
        filtro = f"{filtro_bg};[bg][1:v]overlay=0:0[v]"

    # Só loopa o clipe se ele for de fato menor que a narração — evita
    # abrir o vídeo em modo "loop infinito" quando não é necessário,
    # o que acelera a inicialização do ffmpeg.
    cmd = ["ffmpeg", "-y"]
    if dur_clipe < dur_audio:
        repeticoes = int(dur_audio // dur_clipe) + 1
        cmd += ["-stream_loop", str(repeticoes), "-i", str(clipe_path)]
    else:
        cmd += ["-i", str(clipe_path)]

    cmd += [
        "-i", str(overlay_path),
        "-i", str(audio_path),
        "-filter_complex", filtro,
        "-map", "[v]", "-map", "2:a",
        "-t", str(dur_audio),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
        "-threads", "2",
        "-c:a", "aac", "-b:a", "128k",
        "-pix_fmt", "yuv420p",
        str(saida_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    saida_erro = f"[return code: {result.returncode}]\n{result.stderr}"
    return result.returncode == 0, saida_erro


def processar_job_completo(texto_narracao: str, overlay_path: Path, clipe_path: Path,
                            pasta_trabalho: Path, saida_final: Path, resolucao="1080x1920",
                            modo_enquadramento="cortar", usar_legenda=True, motor_voz="auto",
                            genero_voz="masculina"):
    """Pipeline completo: narração -> timestamps -> legenda -> composição final."""
    pasta_trabalho.mkdir(parents=True, exist_ok=True)

    audio_path = gerar_narracao(texto_narracao, pasta_trabalho, motor_voz, genero_voz)
    duracao = duracao_arquivo(audio_path)

    srt_path = pasta_trabalho / "legenda.srt"
    if usar_legenda:
        timestamps = gerar_timestamps_proporcionais(texto_narracao, duracao)
        blocos = agrupar_em_blocos(timestamps, palavras_por_bloco=3)
        gerar_arquivo_srt(blocos, srt_path)

    ok, erro = compor_video_final(clipe_path, overlay_path, audio_path, srt_path,
                                   saida_final, resolucao, modo_enquadramento, usar_legenda)
    return ok, erro
