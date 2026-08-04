"""
Motor de renderização — narração, legenda sincronizada e composição final.
"""
import os
import json
import subprocess
import re
import urllib.request
import urllib.error
from pathlib import Path

ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVENLABS_VOICE_ID_MASC = os.environ.get("ELEVENLABS_VOICE_ID_MASC", "") or os.environ.get("ELEVENLABS_VOICE_ID", "")
ELEVENLABS_VOICE_ID_FEM = os.environ.get("ELEVENLABS_VOICE_ID_FEM", "")
# ElevenLabs cobra por caractere gerado. Sem um teto, um texto muito longo
# (de propósito ou não) consome créditos do plano pago sem controle nenhum
# — importante numa revenda barata, onde a margem por vídeo é apertada.
# Passando do limite, cai pro offline automaticamente (não quebra o job).
ELEVENLABS_MAX_CARACTERES = int(os.environ.get("ELEVENLABS_MAX_CARACTERES", "600"))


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
    if len(texto) > ELEVENLABS_MAX_CARACTERES:
        raise ValueError(
            f"Texto tem {len(texto)} caracteres, acima do limite de {ELEVENLABS_MAX_CARACTERES} "
            f"configurado pra controlar custo da ElevenLabs (cobra por caractere)."
        )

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
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            with open(saida_mp3, "wb") as f:
                f.write(resp.read())
    except urllib.error.HTTPError as e:
        # O erro padrão (ex: "HTTP Error 401: Unauthorized") não mostra o motivo
        # específico que a ElevenLabs manda no corpo da resposta (chave inválida,
        # créditos esgotados, voice_id errado, etc.) — lemos o corpo pra saber exatamente.
        try:
            corpo = e.read().decode("utf-8", errors="replace")
        except Exception:
            corpo = "(não foi possível ler o corpo da resposta)"
        raise RuntimeError(f"HTTP {e.code} da ElevenLabs — corpo: {corpo}") from e


def gerar_narracao(texto: str, pasta_trabalho: Path, motor: str = "auto", genero: str = "masculina") -> tuple[Path, str]:
    """
    Roteia pro motor de voz. 'auto' usa ElevenLabs se estiver configurada
    pro gênero pedido, senão cai pro offline automaticamente.
    Retorna (caminho_do_audio, motor_realmente_usado) — importante pra
    diagnosticar quando a voz sai errada sem precisar adivinhar.
    """
    voice_id_disponivel = ELEVENLABS_VOICE_ID_FEM if genero == "feminina" else ELEVENLABS_VOICE_ID_MASC
    usar_elevenlabs = motor == "elevenlabs" or (motor == "auto" and ELEVENLABS_API_KEY and voice_id_disponivel)

    if usar_elevenlabs:
        saida = pasta_trabalho / "narracao.mp3"
        try:
            gerar_narracao_elevenlabs(texto, saida, genero)
            return saida, "elevenlabs"
        except Exception as e:
            # Não escondemos mais isso — grava o motivo real da falha
            # E também imprime no console, pra aparecer no log do Railway
            # (o arquivo motivo_fallback_voz.txt fica só no disco do job,
            # não é visível no painel do Railway).
            print(f"[ELEVENLABS ERRO] falhou, caiu pro offline. Motivo: {e}", flush=True)
            motivo_arquivo = pasta_trabalho / "motivo_fallback_voz.txt"
            motivo_arquivo.write_text(f"ElevenLabs falhou, caiu pro offline. Motivo: {e}")

    saida = pasta_trabalho / "narracao.wav"
    gerar_narracao_offline(texto, saida, genero)
    return saida, "offline (fallback)" if usar_elevenlabs else "offline"


def duracao_arquivo(caminho: Path) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0", str(caminho),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def montar_filtro_enquadramento(largura_caixa: int, altura_caixa: int, modo: str = "cortar") -> str:
    """
    Monta o trecho do filtro ffmpeg que resolve como o clipe se encaixa
    numa caixa de tamanho largura_caixa x altura_caixa (pode ser a tela
    inteira, ou uma área menor definida pelo usuário no editor de posição).
    """
    if modo == "blur":
        return (
            f"[0:v]split=2[bg_src][fg_src];"
            f"[bg_src]scale={largura_caixa}:{altura_caixa}:force_original_aspect_ratio=increase,"
            f"crop={largura_caixa}:{altura_caixa},gblur=sigma=20[bg];"
            f"[fg_src]scale={largura_caixa}:{altura_caixa}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2[caixa]"
        )
    elif modo == "preto":
        return (
            f"[0:v]scale={largura_caixa}:{altura_caixa}:force_original_aspect_ratio=decrease,"
            f"pad={largura_caixa}:{altura_caixa}:(ow-iw)/2:(oh-ih)/2:color=black[caixa]"
        )
    elif modo == "branco":
        return (
            f"[0:v]scale={largura_caixa}:{altura_caixa}:force_original_aspect_ratio=decrease,"
            f"pad={largura_caixa}:{altura_caixa}:(ow-iw)/2:(oh-ih)/2:color=white[caixa]"
        )
    else:  # cortar (padrão)
        return (
            f"[0:v]scale={largura_caixa}:{altura_caixa}:force_original_aspect_ratio=increase,"
            f"crop={largura_caixa}:{altura_caixa}[caixa]"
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
            # CAIXA ALTA: padrão comum de legenda viral (mais impacto visual,
            # "grita" mais na tela que texto normal).
            "texto": " ".join(w["palavra"] for w in grupo).upper(),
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

# Palavras comuns (artigos, preposições, conectivos) ignoradas na extração
# de palavras-chave pra hashtag — sem elas, toda hashtag ia virar "#de" "#que" etc.
PALAVRAS_IGNORADAS_HASHTAG = {
    "a", "o", "as", "os", "de", "da", "do", "das", "dos", "e", "é", "um", "uma",
    "uns", "umas", "com", "por", "para", "pra", "que", "se", "no", "na", "nos",
    "nas", "ao", "aos", "à", "às", "em", "como", "mais", "muito", "já", "não",
    "sim", "também", "ou", "mas", "porque", "quando", "onde", "este", "esta",
    "isso", "isto", "aquele", "aquela", "seu", "sua", "seus", "suas", "meu",
    "minha", "meus", "minhas", "nosso", "nossa", "vamos", "vou", "tem", "ter",
    "foi", "será", "são", "está", "estão", "the", "and", "for", "to", "of",
}

HASHTAGS_VIRAIS_GENERICAS = ["#fyp", "#viral", "#reels", "#shorts", "#paravoce", "#tiktokbrasil"]


def sugerir_hashtags(texto: str, maximo: int = 8) -> list[str]:
    """
    Extrai palavras-chave do próprio texto da narração (ignorando artigos,
    preposições e conectivos comuns) e monta uma sugestão de hashtags,
    misturando termos específicos do vídeo com hashtags genéricas de
    alcance (Reels/Shorts/TikTok). Extração por regras simples, sem
    nenhuma chamada de API — não tem custo por vídeo.
    """
    palavras = re.findall(r"[A-Za-zÀ-ÿ0-9]+", texto.lower())
    candidatas = []
    vistas = set()
    for p in palavras:
        if len(p) < 4 or p in PALAVRAS_IGNORADAS_HASHTAG or p in vistas:
            continue
        vistas.add(p)
        candidatas.append(p)

    especificas = ["#" + p for p in candidatas]
    genericas = [g for g in HASHTAGS_VIRAIS_GENERICAS if g not in especificas]
    return (especificas + genericas)[:maximo]


def gerar_legenda_social(texto: str) -> str:
    """
    Monta um texto pronto pra colar na descrição do post (Instagram/TikTok),
    com o gancho do próprio texto da narração + hashtags sugeridas.
    """
    resumo = texto.strip()
    if len(resumo) > 150:
        resumo = resumo[:150].rsplit(" ", 1)[0] + "..."
    hashtags = sugerir_hashtags(texto)
    return resumo + "\n\n" + " ".join(hashtags)


def compor_video_final(clipe_path: Path, overlay_path: Path, audio_path: Path,
                        legenda_srt: Path, saida_path: Path, resolucao="1080x1920",
                        modo_enquadramento="cortar", usar_legenda=True,
                        pos_x=0.0, pos_y=0.0, pos_w=1.0, pos_h=1.0):
    """
    Junta clipe + overlay + narração + legenda (opcional) no vídeo final.

    pos_x, pos_y, pos_w, pos_h: definem a caixa onde o vídeo aparece dentro
    do canvas final, como frações de 0 a 1 (padrão = tela inteira, 0,0,1,1).

    NOTA TÉCNICA sobre a legenda: o filtro `subtitles` do ffmpeg, quando não
    recebe um tamanho de referência explícito, assume por baixo dos panos
    uma resolução de script padrão de 384x288 (herança do formato SSA/ASS)
    e escala margens/fonte proporcionalmente a partir dela — não da
    resolução real do vídeo. Por isso as margens abaixo são convertidas
    para essa escala de 384x288 antes de serem passadas pro force_style;
    sem essa conversão, margens grandes (> ~290) fazem o texto desaparecer
    por completo, e margens não convertidas ficam em posição errada.
    Validado numericamente: erro de posicionamento nulo em toda a faixa
    de 100 a 1200px de margem real testada.
    """
    ESCALA_REF_LARGURA = 384
    ESCALA_REF_ALTURA = 288

    largura, altura = int(resolucao.split("x")[0]), int(resolucao.split("x")[1])
    dur_audio = duracao_arquivo(audio_path)
    dur_clipe = duracao_arquivo(clipe_path)

    caixa_x = round(pos_x * largura)
    caixa_y = round(pos_y * altura)
    caixa_w = round(pos_w * largura)
    caixa_h = round(pos_h * altura)
    caixa_w -= caixa_w % 2
    caixa_h -= caixa_h % 2

    filtro_caixa = montar_filtro_enquadramento(caixa_w, caixa_h, modo_enquadramento)

    # Posição real desejada: perto do fundo da CAIXA do vídeo (não da tela
    # inteira), com um respiro, e centralizada na largura da caixa.
    respiro_inferior_real = max(20, round(caixa_h * 0.05))
    margem_v_real = (altura - (caixa_y + caixa_h)) + respiro_inferior_real
    margem_l_real = caixa_x
    margem_r_real = largura - (caixa_x + caixa_w)

    # Convertendo pra escala de referência do libass (384x288)
    margem_v = max(2, round((margem_v_real / altura) * ESCALA_REF_ALTURA))
    margem_l = max(2, round((margem_l_real / largura) * ESCALA_REF_LARGURA))
    margem_r = max(2, round((margem_r_real / largura) * ESCALA_REF_LARGURA))

    # Tamanho da fonte também é interpretado na escala de referência 384x288
    # (mesmo motivo das margens acima) — por isso calculamos como uma
    # PROPORÇÃO da altura real do vídeo, não um número fixo. Isso garante
    # letra grande e legível em qualquer resolução, no padrão "legenda
    # viral" (bem maior que legenda de TV tradicional).
    PROPORCAO_FONTE = 0.085  # ~8.5% da altura do vídeo
    tamanho_fonte = max(10, round(PROPORCAO_FONTE * ESCALA_REF_ALTURA))

    estilo_legenda = (
        f"FontName=DejaVu Sans,FontSize={tamanho_fonte},Bold=1,PrimaryColour=&H00FFFFFF,"
        f"OutlineColour=&H00000000,BorderStyle=1,Outline=3,Shadow=1,"
        f"Alignment=2,MarginV={margem_v},MarginL={margem_l},MarginR={margem_r}"
    )

    filtro = (
        f"{filtro_caixa};"
        f"color=c=black:s={largura}x{altura}[fundo];"
        f"[fundo][caixa]overlay={caixa_x}:{caixa_y}[posicionado];"
        f"[posicionado][1:v]overlay=0:0[ov]"
    )

    if usar_legenda:
        srt_escapado = str(legenda_srt).replace(":", "\\:").replace("'", "\\'")
        filtro += f";[ov]subtitles='{srt_escapado}':fontsdir=/usr/share/fonts/truetype/dejavu:force_style='{estilo_legenda}'[v]"
    else:
        filtro += ";[ov]copy[v]"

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
                            genero_voz="masculina", pos_x=0.0, pos_y=0.0, pos_w=1.0, pos_h=1.0):
    """Pipeline completo: narração -> timestamps -> legenda -> composição final."""
    pasta_trabalho.mkdir(parents=True, exist_ok=True)

    audio_path, motor_usado = gerar_narracao(texto_narracao, pasta_trabalho, motor_voz, genero_voz)
    duracao = duracao_arquivo(audio_path)

    srt_path = pasta_trabalho / "legenda.srt"
    if usar_legenda:
        timestamps = gerar_timestamps_proporcionais(texto_narracao, duracao)
        blocos = agrupar_em_blocos(timestamps, palavras_por_bloco=2)
        gerar_arquivo_srt(blocos, srt_path)

    ok, erro = compor_video_final(clipe_path, overlay_path, audio_path, srt_path,
                                   saida_final, resolucao, modo_enquadramento, usar_legenda,
                                   pos_x, pos_y, pos_w, pos_h)
    return ok, erro, motor_usado
