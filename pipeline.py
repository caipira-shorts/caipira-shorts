"""Pipeline do canal caipira (Seu Tião): tema -> roteiro (Gemini) -> voz (edge-tts)
-> imagens por cena -> vídeo 1080x1920 (ffmpeg) -> YouTube.
Roda inteiro no GitHub Actions."""
import asyncio, json, os, pathlib, subprocess, sys, time, urllib.parse

import edge_tts
import requests

ROOT = pathlib.Path(__file__).parent
TMP = ROOT / "tmp"
OUT = ROOT / "saida"
ESTADO = ROOT / "estado" / "usados.json"

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
MODELOS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-flash-latest,gemini-3.1-flash-lite").split(",")]
VOZ = os.environ.get("VOZ", "pt-BR-AntonioNeural")
PRIVACY = os.environ.get("PRIVACY_STATUS", "private")
TESTAR = os.environ.get("TESTAR", "0") == "1"
TEMA_FORCADO = os.environ.get("TEMA", "").strip()
DESTINOS = [d.strip() for d in os.environ.get("DESTINOS", "youtube").split(",") if d.strip()]
GRAPH = "https://graph.facebook.com/v25.0"

PERSONAGEM = ("simple 2D cartoon character, round white head, small black dot eyes, expressive "
              "eyebrows, straw hat with red band, patched blue shirt, brown work pants, "
              "Brazilian rural farmer called Seu Tiao, flat vector style")
CENARIO = ("painterly background, Brazilian countryside, soft brush strokes, warm golden light, "
           "vertical 9:16, no text, no letters")


# ---------- tema ----------
def proximo_tema():
    if TEMA_FORCADO:
        return TEMA_FORCADO
    usados = json.loads(ESTADO.read_text()) if ESTADO.exists() else []
    for linha in (ROOT / "temas.txt").read_text(encoding="utf-8").splitlines():
        t = linha.strip()
        if t and not t.startswith("#") and t not in usados:
            return t
    sys.exit("Sem temas pendentes em temas.txt")


def marcar_usado(tema):
    usados = json.loads(ESTADO.read_text()) if ESTADO.exists() else []
    usados.append(tema)
    ESTADO.parent.mkdir(exist_ok=True)
    ESTADO.write_text(json.dumps(usados, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------- roteiro ----------
PROMPT = """Você escreve roteiros de Shorts de humor com o personagem Seu Tião, um caipira simpático
e sabido do interior do Brasil, que explica uma modernidade usando comparações da roça.

Tema: {tema}

Regras:
- Exatamente 10 cenas.
- "narracao": português do Brasil, sotaque leve (no máximo um "nóis" ou "uai" no vídeo todo),
  uma frase por cena com até 14 palavras. Total entre 90 e 115 palavras.
- Cena 1 é um gancho forte. Cena 8 tem a virada engraçada. Cena 9 traz uma moral de sabedoria.
  Cena 10 convida a se inscrever e anuncia o próximo tema.
- "legenda": 1 a 3 palavras em maiúsculas que resumem a cena.
- "cena": descrição visual em inglês (ação, objetos, lugar), SEM descrever o rosto ou a roupa
  do Seu Tião.
- Explique a modernidade de forma correta, sem inventar fatos.
Responda SOMENTE com JSON: {{"titulo": "até 70 caracteres, sem hashtag", "descricao": "2 linhas",
"cenas": [{{"narracao": "", "legenda": "", "cena": ""}}]}}"""


def gerar_roteiro(tema):
    ultimo = None
    for modelo in MODELOS:
        for _ in range(2):
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
                    params={"key": GEMINI_KEY},
                    json={"contents": [{"parts": [{"text": PROMPT.format(tema=tema)}]}],
                          "generationConfig": {"responseMimeType": "application/json",
                                               "temperature": 0.9}},
                    timeout=90)
                r.raise_for_status()
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                dados = json.loads(txt.strip().removeprefix("```json").removesuffix("```"))
                cenas = dados["cenas"]
                assert 6 <= len(cenas) <= 14
                assert all(c["narracao"] and c["legenda"] and c["cena"] for c in cenas)
                print(f"Roteiro gerado com {modelo}")
                return dados
            except Exception as e:
                ultimo = e
                print(f"Falha em {modelo}: {e}")
                time.sleep(3)
    raise RuntimeError(f"Gemini não respondeu: {ultimo}")


# ---------- voz ----------
async def _tts(texto, caminho):
    await edge_tts.Communicate(texto, VOZ, rate="-5%", pitch="-8Hz").save(str(caminho))


def duracao(caminho):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(caminho)], capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


# ---------- imagens ----------
def baixar_imagem(cena, i):
    caminho = TMP / f"cena{i:02d}.jpg"
    prompt = f"{PERSONAGEM}, {cena}, {CENARIO}"
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt) +
           f"?width=720&height=1280&nologo=true&seed={1000 + i}")
    for t in range(4):
        try:
            r = requests.get(url, timeout=120)
            if r.ok and r.headers.get("content-type", "").startswith("image"):
                caminho.write_bytes(r.content)
                return caminho, True
        except Exception as e:
            print(f"Imagem {i}, tentativa {t + 1}: {e}")
        time.sleep(6 * (t + 1))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=0x6b8e4e:s=720x1280", "-frames:v", "1", str(caminho)], check=True)
    return caminho, False


# ---------- vídeo ----------
FILTRO = (
    "[0:v]split[a][b];"
    "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:5[bg];"
    "[b]scale=1000:1780:force_original_aspect_ratio=increase,crop=1000:1780,"
    "zoompan=z='min(1+0.0007*on,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=920x1640:fps=30,"
    "pad=936:1656:8:8:white[fg];"
    "[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[v]")


def clipe(img, audio, dur, saida):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                    "-loop", "1", "-framerate", "30", "-t", f"{dur:.3f}", "-i", str(img),
                    "-i", str(audio), "-filter_complex", FILTRO,
                    "-map", "[v]", "-map", "1:a", "-af", "apad", "-t", f"{dur:.3f}", "-r", "30",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", str(saida)],
                   check=True)


def tempo_ass(s):
    h, resto = divmod(s, 3600)
    m, seg = divmod(resto, 60)
    return f"{int(h)}:{int(m):02d}:{seg:05.2f}"


def gerar_ass(blocos, caminho):
    """blocos: lista de (inicio, fala_dur, narracao). Legenda de 2 palavras por vez."""
    cab = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
           "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,"
           "BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,"
           "Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
           "Style: Padrao,Montserrat ExtraBold,96,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,"
           "-1,0,0,0,100,100,0,0,1,7,2,5,60,60,0,1\n\n"
           "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")
    linhas = []
    for inicio, fala, texto in blocos:
        palavras = texto.split()
        grupos = [" ".join(palavras[i:i + 2]) for i in range(0, len(palavras), 2)]
        total = sum(len(g) for g in grupos) or 1
        t = inicio
        for g in grupos:
            d = fala * len(g) / total
            linhas.append(f"Dialogue: 0,{tempo_ass(t)},{tempo_ass(t + d)},Padrao,,0,0,0,,{g}")
            t += d
    caminho.write_text(cab + "\n".join(linhas) + "\n", encoding="utf-8")


def montar(dados):
    TMP.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    clipes, blocos, t0, falhas = [], [], 0.0, 0
    for i, c in enumerate(dados["cenas"], 1):
        mp3 = TMP / f"voz{i:02d}.mp3"
        asyncio.run(_tts(c["narracao"], mp3))
        fala = duracao(mp3)
        dur = fala + 0.25
        img, ok = baixar_imagem(c["cena"], i)
        falhas += 0 if ok else 1
        saida = TMP / f"clipe{i:02d}.mp4"
        clipe(img, mp3, dur, saida)
        clipes.append(saida)
        blocos.append((t0, fala, c["narracao"]))
        t0 += dur
        print(f"Cena {i}/{len(dados['cenas'])} pronta ({dur:.1f}s)")
    if falhas > 3:
        raise RuntimeError(f"{falhas} imagens falharam, abortando para não publicar vídeo ruim")

    (TMP / "lista.txt").write_text("".join(f"file '{p.name}'\n" for p in clipes))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", "lista.txt", "-c", "copy", "sem_legenda.mp4"], cwd=TMP, check=True)
    gerar_ass(blocos, TMP / "legenda.ass")
    final = OUT / "short.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", "sem_legenda.mp4",
                    "-vf", "ass=legenda.ass", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "copy", "-movflags", "+faststart", str(final.resolve())], cwd=TMP, check=True)
    print(f"Vídeo final: {final} ({t0:.0f}s)")
    return final


# ---------- YouTube ----------
def enviar(video, titulo, descricao):
    tok = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["YT_CLIENT_ID"],
        "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"],
        "grant_type": "refresh_token"}, timeout=60)
    tok.raise_for_status()
    auth = {"Authorization": "Bearer " + tok.json()["access_token"]}
    meta = {"snippet": {"title": (titulo + " #Shorts")[:100],
                        "description": descricao + "\n\n#Shorts #humor #caipira #tecnologia",
                        "categoryId": "23", "defaultLanguage": "pt"},
            "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False}}
    ini = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={**auth, "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4"}, json=meta, timeout=60)
    ini.raise_for_status()
    with open(video, "rb") as f:
        up = requests.put(ini.headers["Location"], data=f,
                          headers={"Content-Type": "video/mp4"}, timeout=900)
    up.raise_for_status()
    return up.json()["id"]


# ---------- Instagram (Reels) ----------
def enviar_instagram(video, legenda):
    uid, tok = os.environ["IG_USER_ID"], os.environ["IG_TOKEN"]
    r = requests.post(f"{GRAPH}/{uid}/media", data={
        "media_type": "REELS", "upload_type": "resumable", "share_to_feed": "true",
        "caption": legenda[:2200], "access_token": tok}, timeout=60)
    r.raise_for_status()
    info = r.json()
    cid = info["id"]
    uri = info.get("uri", f"https://rupload.facebook.com/ig-api-upload/v25.0/{cid}")
    with open(video, "rb") as f:
        up = requests.post(uri, headers={"Authorization": "OAuth " + tok, "offset": "0",
                                         "file_size": str(os.path.getsize(video))},
                           data=f, timeout=300)
    up.raise_for_status()
    for _ in range(45):
        st = requests.get(f"{GRAPH}/{cid}", params={"fields": "status_code", "access_token": tok},
                          timeout=30).json().get("status_code")
        print("Status do container:", st)
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram recusou o vídeo: {st}")
        time.sleep(8)
    else:
        raise RuntimeError("Instagram demorou demais para processar")
    pub = requests.post(f"{GRAPH}/{uid}/media_publish",
                        data={"creation_id": cid, "access_token": tok}, timeout=60)
    pub.raise_for_status()
    return pub.json()["id"]


def main():
    tema = proximo_tema()
    print("Tema:", tema)
    dados = gerar_roteiro(tema)
    OUT.mkdir(exist_ok=True)
    (OUT / "roteiro.json").write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    video = montar(dados)
    if TESTAR:
        print("Modo teste: não publicou. Baixe o vídeo em Artifacts.")
        return
    ok = 0
    if "youtube" in DESTINOS:
        try:
            vid = enviar(video, dados["titulo"], dados["descricao"])
            print(f"YouTube ({PRIVACY}): https://youtube.com/shorts/{vid}")
            ok += 1
        except Exception as e:
            print("FALHOU no YouTube:", e)
    if "instagram" in DESTINOS:
        try:
            legenda = (f"{dados['titulo']}\n\n{dados['descricao']}\n\n"
                       "#caipira #humor #tecnologia #reels #seutiao")
            mid = enviar_instagram(video, legenda)
            print("Instagram publicado, id:", mid)
            ok += 1
        except Exception as e:
            print("FALHOU no Instagram:", e)
    if ok == 0:
        sys.exit("Nenhum destino publicou")
    if not TEMA_FORCADO:
        marcar_usado(tema)


if __name__ == "__main__":
    main()
