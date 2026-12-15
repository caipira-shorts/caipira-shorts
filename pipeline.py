"""Pipeline do canal caipira (Seu Tião): tema -> roteiro (Gemini) -> voz (edge-tts)
-> imagens por cena -> vídeo 1080x1920 (ffmpeg) -> YouTube.
Roda inteiro no GitHub Actions."""
import asyncio, base64, csv, datetime, io, json, os, pathlib, re, subprocess, sys, time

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
MODELO_VOZ = os.environ.get("MODELO_VOZ", "gemini-3.8-flash-tts")
VOZ_GEMINI = os.environ.get("VOZ_GEMINI", "Algenib")  # voz masculina rouca
ESTILO = ("Fale em português do Brasil como um velho lavrador do interior de São Paulo, com sotaque "
          "caipira muito carregado do começo ao fim, R bem puxado e enrolado (porrta, carrne, verrde), nunca em sotaque neutro, devagar, tom bem-humorado de contador de causos, fazendo uma pausa longa de um segundo entre um parágrafo e outro")
SHEET_ID = os.environ.get("SHEET_ID") or "14HEd8TSmgg8YfTFHQTFLQyYutFEPFzo5Oec_Md_XX3Y"
PRIVACY = os.environ.get("PRIVACY_STATUS", "private")
# 0 = o vídeo fica privado até você aprovar. N > 0 = sobe privado e o YouTube o torna
# público sozinho daqui a N horas (você revisa nesse intervalo e apaga se não gostar).
HORAS_ATE_PUBLICAR = float(os.environ.get("HORAS_ATE_PUBLICAR") or 0)
# Trava de fila: se já houver tantos vídeos privados esperando aprovação, não gera outro (0 = sem trava).
MAX_PRIVADOS_PENDENTES = int(os.environ.get("MAX_PRIVADOS_PENDENTES") or 0)
TESTAR = os.environ.get("TESTAR", "0") == "1"
# A voz do Seu Tião é sempre a caipira do Gemini. Se ela falhar, o script para, mesmo em teste.
# A voz reserva (sem sotaque) só entra com PERMITIR_VOZ_RESERVA=1.
PERMITIR_VOZ_RESERVA = os.environ.get("PERMITIR_VOZ_RESERVA", "0") == "1"
TEMA_FORCADO = os.environ.get("TEMA", "").strip()
DESTINOS = [d.strip() for d in os.environ.get("DESTINOS", "youtube").split(",") if d.strip()]
GRAPH = "https://graph.facebook.com/v25.0"

# O Seu Tião é um desenho fixo (tiao_fechada.png / tiao_aberta.png); a IA faz só o cenário.
# ---------- tema ----------
def lista_de_temas():
    """Coluna A da planilha do Google (compartilhada como leitor). Se falhar, usa o temas.txt."""
    try:
        r = requests.get(f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv", timeout=60)
        r.raise_for_status()
        if "text/csv" not in r.headers.get("content-type", ""):
            raise RuntimeError("a planilha não está compartilhada como 'qualquer pessoa com o link'")
        linhas = csv.reader(io.StringIO(r.content.decode("utf-8-sig")))
        temas = [l[0].strip() for l in linhas if l and l[0].strip()]
        temas = [t for t in temas if t.lower() != "tema"]
        if not temas:
            raise RuntimeError("planilha vazia")
        print(f"{len(temas)} temas lidos da planilha")
        return temas
    except Exception as e:
        print("Não li a planilha, usando temas.txt:", e)
        linhas = (ROOT / "temas.txt").read_text(encoding="utf-8").splitlines()
        return [l.strip() for l in linhas if l.strip() and not l.strip().startswith("#")]


def chave(tema):
    """Normaliza o tema para comparar: ignora maiúsculas, espaços extras e pontuação final."""
    return re.sub(r"\s+", " ", tema).strip().casefold().rstrip(".!?…")


def escolher_temas():
    """Devolve (tema do vídeo, tema seguinte)."""
    usados = {chave(t) for t in (json.loads(ESTADO.read_text(encoding="utf-8")) if ESTADO.exists() else [])}
    fila = [t for t in lista_de_temas()
            if chave(t) not in usados and chave(t) != chave(TEMA_FORCADO)]
    if TEMA_FORCADO:
        fila.insert(0, TEMA_FORCADO)
    if not fila:
        sys.exit("Sem temas pendentes")
    return fila[0], (fila[1] if len(fila) > 1 else "")


def marcar_usado(tema):
    usados = json.loads(ESTADO.read_text(encoding="utf-8")) if ESTADO.exists() else []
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
  Cena 10 convida a se inscrever. {chamada}
- "legenda": 1 a 3 palavras em maiúsculas que resumem a cena.
- "cena": descrição em inglês SOMENTE do cenário e dos objetos, sem nenhuma pessoa, animal
  falante ou personagem, e sem citar o Seu Tião. Deixe o objeto principal grande, no centro e na metade de cima.
- Explique a modernidade de forma correta, sem inventar fatos.
Responda SOMENTE com JSON: {{"titulo": "até 70 caracteres, sem hashtag", "descricao": "2 linhas",
"cenas": [{{"narracao": "", "legenda": "", "cena": ""}}]}}"""


def gerar_roteiro(tema, seguinte=""):
    chamada = (f'Nela, anuncie que o próximo causo é sobre "{seguinte}".' if seguinte
               else "Não anuncie o próximo tema.")
    ultimo = None
    for modelo in MODELOS:
        for _ in range(2):
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{modelo}:generateContent",
                    params={"key": GEMINI_KEY},
                    json={"contents": [{"parts": [{"text": PROMPT.format(tema=tema, chamada=chamada)}]}],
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


TROCAS = {"você": "ocê", "vocês": "ocês", "para": "pra", "está": "tá", "estão": "tão", "estou": "tô",
          "mulher": "muié", "melhor": "mió", "olha": "óia", "trabalho": "trabaio", "filho": "fio",
          "vamos": "vamo", "também": "tamém", "quer": "qué", "qualquer": "qualqué"}


def caipirar(texto):
    """Muda só o que é FALADO; a legenda continua com a escrita normal."""
    def troca(m):
        p = m.group(0)
        n = TROCAS.get(p.lower())
        if n is None:
            n = re.sub(r"^(\w{2,}[aei])ndo$", r"\1no", p)              # falando -> falano
            n = re.sub(r"^(\w{2,})([aei])r$",                          # falar -> falá
                       lambda g: g[1] + {"a": "á", "e": "ê", "i": "í"}[g[2].lower()], n)
        return n[0].upper() + n[1:] if p[0].isupper() else n
    return re.sub(r"\w+", troca, texto)


def _resumo_erro_gemini(r):
    """Resume o erro do Gemini mostrando QUAL cota estourou e quando tenta de novo (o corte em 300
    caracteres escondia justamente essa parte)."""
    try:
        e = r.json()["error"]
    except Exception:
        return f"{r.status_code}: {r.text[:1500]}"
    partes = [f"{r.status_code} {e.get('status', '')}".strip(), (e.get("message") or "").strip()[:1200]]
    for d in e.get("details", []):
        tipo = d.get("@type", "")
        if tipo.endswith("QuotaFailure"):
            for v in d.get("violations", []):
                partes.append(f"cota: {v.get('quotaId') or v.get('quotaMetric')} "
                              f"{v.get('quotaDimensions', '')}".strip())
        elif tipo.endswith("RetryInfo") and d.get("retryDelay"):
            partes.append(f"tentar de novo em: {d['retryDelay']}")
    return " | ".join(x for x in partes if x)


def _voz_gemini(texto, caminho):
    for tentativa in range(4):
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{MODELO_VOZ}:generateContent",
            headers={"x-goog-api-key": GEMINI_KEY},
            json={"contents": [{"role": "user", "parts": [{"text": texto, "speech_metadata": {"style": ESTILO}}]}],
                  "generationConfig": {"responseModalities": ["AUDIO"],
                                       "speechConfig": {"voiceConfig": {"voice": VOZ_GEMINI}}}},
            timeout=120)
        cota_diaria = r.status_code == 429 and "PerDay" in r.text  # esperar 30s não resolve
        if r.status_code in (429, 500, 503) and tentativa < 3 and not cota_diaria:
            time.sleep(30)
            continue
        if not r.ok:
            raise RuntimeError(_resumo_erro_gemini(r))
        audio = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        caminho.write_bytes(base64.b64decode(audio))
        return


def _silencios(caminho):
    """Lista (início, fim) das pausas do áudio, ignorando o começo e o fim do arquivo."""
    log = subprocess.run(["ffmpeg", "-i", str(caminho), "-af", "silencedetect=noise=-35dB:d=0.25",
                          "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
    inicios = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", log)]
    fins = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    total = duracao(caminho)
    return [(i, f) for i, f in zip(inicios, fins) if i > 0.2 and f < total - 0.2]


def _dividir_audio(completo, textos):
    """Corta a narração única em um arquivo por cena, nas pausas entre as frases."""
    total, n = duracao(completo), len(textos)
    pausas = _silencios(completo)
    if len(pausas) < n - 1:
        raise RuntimeError(f"achei só {len(pausas)} pausas para separar {n} cenas")
    letras = sum(len(t) for t in textos)
    esperado = [total * sum(len(t) for t in textos[:k]) / letras for k in range(1, n)]

    def custo(k, j):  # perto de onde a frase deve acabar; pausa longa conta a favor
        ini, fim = pausas[j]
        return abs((ini + fim) / 2 - esperado[k]) - 6 * (fim - ini)

    # escolhe n-1 pausas, em ordem, com o menor custo somado
    melhor = {j: (custo(0, j), [j]) for j in range(len(pausas))}
    for k in range(1, n - 1):
        novo = {}
        for j in range(k, len(pausas)):
            antes = [melhor[i] for i in melhor if i < j]
            if antes:
                c, caminho_ = min(antes)
                novo[j] = (c + custo(k, j), caminho_ + [j])
        melhor = novo
    escolhidas = [pausas[j] for j in min(melhor.values())[1]]

    inicios = [0.0] + [max(fim - 0.08, 0) for _, fim in escolhidas]
    fins = [ini + 0.12 for ini, _ in escolhidas] + [total]
    arquivos = []
    for i, (ini, fim) in enumerate(zip(inicios, fins), 1):
        arquivos.append(TMP / f"voz{i:02d}.wav")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(completo),
                        "-ss", f"{ini:.3f}", "-to", f"{fim:.3f}", str(arquivos[-1])], check=True)
    return arquivos


def gerar_vozes(cenas):
    """Uma única chamada ao Gemini para o vídeo inteiro (a cota gratuita é de 10 por dia), depois
    corta por cena. Se falhar, para: nenhum vídeo sai sem o sotaque do Seu Tião."""
    textos = [caipirar(c["narracao"]) for c in cenas]
    try:
        completo = TMP / "narracao.wav"
        _voz_gemini("\n\n".join(textos), completo)
        arquivos = _dividir_audio(completo, textos)
        print(f"Voz do Gemini pronta: 1 chamada, {len(arquivos)} cenas")
        return arquivos
    except Exception as e:
        if not PERMITIR_VOZ_RESERVA:
            sys.exit(f"Voz do Gemini falhou ({e}). Nada foi publicado e o tema não foi gasto; "
                     "a próxima execução tenta de novo.")
        print("Voz do Gemini falhou, usando a voz reserva:", e)
    arquivos = []
    for i, t in enumerate(textos, 1):
        arquivos.append(TMP / f"voz{i:02d}.mp3")
        asyncio.run(_tts(t, arquivos[-1]))
    return arquivos


def duracao(caminho):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(caminho)], capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


# ---------- cenários: desenhos fixos cenario_1.png a cenario_5.png ----------
# ---------- vídeo ----------
FILTRO = (
    "[0:v]split[a][b];"
    "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:5[bg];"
    "[b]scale=1000:1780:force_original_aspect_ratio=increase,crop=1000:1780,"
    "zoompan=z='min(1+0.0007*on,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=920x1640:fps=30,"
    "pad=936:1656:8:8:white[fg];"
    "[bg][fg]overlay=(W-w)/2:(H-h)/2[base];"
    "{lado}"
    "[base][c]overlay=x='{x}':y='{y}'[p];"
    "[p][o]overlay=x='{x}':y='{y}':enable='lt(t,{fala})*lt(mod(t,0.36),0.18)',"
    "format=yuv420p[v]")

POSES = ["abertos", "apontando", "pensando", "parado", "apontando"]


def clipe(img, audio, dur, saida, n=0):
    pose = POSES[n % len(POSES)]
    direita = n % 2 == 1  # alterna o lado em que o Seu Tião entra
    fala = f"{dur - 0.25:.3f}"
    lado = ("[2:v]hflip[c];[3:v]hflip[o];" if direita else "[2:v]null[c];[3:v]null[o];")
    x = "W-(w+20)*min(t/0.4,1)" if direita else "-w+(w+20)*min(t/0.4,1)"
    y = f"880-16*abs(sin(t*7))*lt(t,{fala})"
    filtro = (FILTRO.replace("{lado}", lado).replace("{x}", x).replace("{y}", y)
              .replace("{fala}", fala))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                    "-loop", "1", "-framerate", "30", "-t", f"{dur:.3f}", "-i", str(img),
                    "-i", str(audio),
                    "-i", str(ROOT / f"tiao_{pose}_fechada.png"),
                    "-i", str(ROOT / f"tiao_{pose}_aberta.png"),
                    "-filter_complex", filtro,
                    "-map", "[v]", "-map", "1:a", "-af", "apad", "-t", f"{dur:.3f}", "-r", "30",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", str(saida)],
                   check=True)


def tempo_ass(s):
    h, resto = divmod(s, 3600)
    m, seg = divmod(resto, 60)
    return f"{int(h)}:{int(m):02d}:{seg:05.2f}"


def gerar_ass(blocos, caminho, placas=()):
    """blocos: lista de (inicio, fala_dur, narracao). Legenda de 2 palavras por vez."""
    cab = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
           "[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,"
           "BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,"
           "Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
           "Style: Padrao,Montserrat ExtraBold,96,&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,"
           "-1,0,0,0,100,100,0,0,1,7,2,8,60,60,260,1\n"
           "Style: Placa,Montserrat ExtraBold,82,&H00B8EBFF,&H00B8EBFF,&H00244A7A,&H00244A7A,"
           "-1,0,0,0,100,100,0,0,3,22,0,8,90,90,560,1\n\n"
           "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")
    linhas = [f"Dialogue: 1,{tempo_ass(i)},{tempo_ass(i + d)},Placa,,0,0,0,,{p.upper()}"
              for i, d, p in placas]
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
    clipes, blocos, placas, t0 = [], [], [], 0.0
    audios = gerar_vozes(dados["cenas"])
    for i, c in enumerate(dados["cenas"], 1):
        mp3 = audios[i - 1]
        fala = duracao(mp3)
        dur = fala + 0.25
        img = ROOT / f"cenario_{(i - 1) // 2 % 5 + 1}.png"
        saida = TMP / f"clipe{i:02d}.mp4"
        clipe(img, mp3, dur, saida, i - 1)
        clipes.append(saida)
        blocos.append((t0, fala, c["narracao"]))
        placas.append((t0, dur, c["legenda"]))
        t0 += dur
        print(f"Cena {i}/{len(dados['cenas'])} pronta ({dur:.1f}s)")

    (TMP / "lista.txt").write_text("".join(f"file '{p.name}'\n" for p in clipes))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                    "-i", "lista.txt", "-c", "copy", "sem_legenda.mp4"], cwd=TMP, check=True)
    gerar_ass(blocos, TMP / "legenda.ass", placas)
    final = OUT / "short.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", "sem_legenda.mp4",
                    "-vf", "ass=legenda.ass", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                    "-c:a", "copy", "-movflags", "+faststart", str(final.resolve())], cwd=TMP, check=True)
    print(f"Vídeo final: {final} ({t0:.0f}s)")
    return final


# ---------- YouTube ----------
def _upload_retomavel(url, video):
    """Envia o arquivo com retomada: se a conexão cair, pergunta ao YouTube até onde chegou
    e continua dali (evita falhar ou publicar o mesmo vídeo duas vezes)."""
    total = os.path.getsize(video)
    offset = 0
    for tentativa in range(6):
        try:
            if tentativa:
                st = requests.put(url, headers={"Content-Length": "0",
                                                "Content-Range": f"bytes */{total}"}, timeout=60)
                if st.status_code in (200, 201):
                    return st.json()["id"]
                if st.status_code == 308:
                    faixa = st.headers.get("Range")
                    offset = int(faixa.split("-")[1]) + 1 if faixa else 0
                elif st.status_code < 500:
                    st.raise_for_status()
            with open(video, "rb") as f:
                f.seek(offset)
                up = requests.put(url, data=f, timeout=900, headers={
                    "Content-Type": "video/mp4", "Content-Length": str(total - offset),
                    "Content-Range": f"bytes {offset}-{total - 1}/{total}"})
            if up.status_code in (200, 201):
                return up.json()["id"]
            if up.status_code < 500 and up.status_code != 308:
                up.raise_for_status()
            print(f"Upload incompleto ({up.status_code}), tentando retomar...")
        except (requests.ConnectionError, requests.Timeout) as e:
            print(f"Conexão caiu no upload ({e.__class__.__name__}), tentando retomar...")
        time.sleep(5 * (tentativa + 1))
    raise RuntimeError("Upload para o YouTube falhou depois de várias tentativas")


def _token_youtube():
    tok = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["YT_CLIENT_ID"],
        "client_secret": os.environ["YT_CLIENT_SECRET"],
        "refresh_token": os.environ["YT_REFRESH_TOKEN"],
        "grant_type": "refresh_token"}, timeout=60)
    if not tok.ok:
        dica = ""
        if "invalid_grant" in tok.text:
            dica = (" -> o YT_REFRESH_TOKEN expirou ou foi revogado. Se o app OAuth está em 'Testing', "
                    "o token dura só 7 dias: mude para 'In production' e gere um token novo.")
        raise RuntimeError(f"Falha ao renovar o token do YouTube ({tok.status_code}): {tok.text[:200]}{dica}")
    return tok.json()["access_token"]


def privados_pendentes():
    """Conta os vídeos privados do canal que esperam aprovação (ignora os agendados, que vão
    ao ar sozinhos). Devolve None se não conseguir contar: nesse caso a trava não bloqueia."""
    try:
        auth = {"Authorization": "Bearer " + _token_youtube()}
        base = "https://www.googleapis.com/youtube/v3"
        ch = requests.get(f"{base}/channels", headers=auth, timeout=60,
                          params={"part": "contentDetails", "mine": "true"})
        if ch.status_code == 403:
            print("Trava de fila desligada: o token não tem permissão de leitura. Gere o refresh token "
                  "com os dois escopos (youtube.upload e youtube.readonly) para ativá-la.")
            return None
        ch.raise_for_status()
        uploads = ch.json()["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        it = requests.get(f"{base}/playlistItems", headers=auth, timeout=60,
                          params={"part": "contentDetails", "playlistId": uploads, "maxResults": 50})
        it.raise_for_status()
        ids = [i["contentDetails"]["videoId"] for i in it.json().get("items", [])]
        if not ids:
            return 0
        vs = requests.get(f"{base}/videos", headers=auth, timeout=60,
                          params={"part": "status", "id": ",".join(ids)})
        vs.raise_for_status()
        return sum(1 for v in vs.json().get("items", [])
                   if v["status"]["privacyStatus"] == "private" and not v["status"].get("publishAt"))
    except Exception as e:
        print("Não consegui contar os vídeos privados, seguindo sem a trava:", e)
        return None


def enviar(video, titulo, descricao):
    auth = {"Authorization": "Bearer " + _token_youtube()}
    status = {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False}
    if HORAS_ATE_PUBLICAR > 0:
        quando = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=HORAS_ATE_PUBLICAR)
        status["privacyStatus"] = "private"  # exigido pelo YouTube para publicação agendada
        status["publishAt"] = quando.strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"Publicação agendada para {status['publishAt']} (UTC)")
    meta = {"snippet": {"title": (titulo + " #Shorts")[:100],
                        "description": descricao + "\n\n#Shorts #humor #caipira #tecnologia",
                        "categoryId": "23", "defaultLanguage": "pt"},
            "status": status}
    ini = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={**auth, "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4"}, json=meta, timeout=60)
    ini.raise_for_status()
    return _upload_retomavel(ini.headers["Location"], video)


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


def fila_cheia():
    """True se a trava manda pular esta execução (antes de gastar tema, Gemini ou tempo)."""
    if TESTAR or MAX_PRIVADOS_PENDENTES <= 0 or "youtube" not in DESTINOS:
        return False
    n = privados_pendentes()
    if n is None or n < MAX_PRIVADOS_PENDENTES:
        if n is not None:
            print(f"Fila de aprovação: {n} privado(s) de no máximo {MAX_PRIVADOS_PENDENTES}.")
        return False
    msg = (f"Fila cheia: {n} vídeo(s) privado(s) esperando aprovação (limite {MAX_PRIVADOS_PENDENTES}). "
           "Nada foi gerado e nenhum tema foi gasto. Aprove ou apague vídeos no YouTube Studio.")
    print(msg)
    resumo = os.environ.get("GITHUB_STEP_SUMMARY")
    if resumo:
        with open(resumo, "a", encoding="utf-8") as f:
            f.write(f"### ⏸️ Publicação pausada\n{msg}\n")
    return True


def main():
    if fila_cheia():
        return
    tema, seguinte = escolher_temas()
    print("Tema:", tema, "| próximo:", seguinte or "-")
    dados = gerar_roteiro(tema, seguinte)
    OUT.mkdir(exist_ok=True)
    (OUT / "roteiro.json").write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / "titulo_descricao.txt").write_text(
        f"TÍTULO:\n{dados['titulo']} #Shorts\n\nDESCRIÇÃO:\n{dados['descricao']}\n\n"
        "#Shorts #humor #caipira #tecnologia\n", encoding="utf-8")
    video = montar(dados)
    if TESTAR:
        print("Modo teste: não publicou. Baixe o vídeo em Artifacts.")
        return
    ok = 0
    marcado = False
    if "youtube" in DESTINOS:
        try:
            vid = enviar(video, dados["titulo"], dados["descricao"])
            print(f"YouTube ({PRIVACY}): https://youtube.com/shorts/{vid}")
            ok += 1
            if not TEMA_FORCADO:  # grava já, para não repetir o tema se algo falhar depois
                marcar_usado(tema)
                marcado = True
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
    if not TEMA_FORCADO and not marcado:
        marcar_usado(tema)


if __name__ == "__main__":
    main()
