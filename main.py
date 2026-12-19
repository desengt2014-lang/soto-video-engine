"""
video-engine  ·  FastAPI + FFmpeg + edge-tts
------------------------------------------------------------
POST /editar_avanzado
    Recibe un clip crudo (.mp4), música opcional (.mp3) y un guion.
    Si existe sigueme.mp4 en la raíz, lo pega automáticamente al final.
    Devuelve un ZIP con N variantes únicas en 1080x1920 (9:16).

POST /variantes_capcut
    Recibe un video ya editado en CapCut (.mp4).
    Devuelve un ZIP con N variantes en alta calidad (CRF 19, preset veryfast).

POST /preparar_proxy
    Recibe un video largo (.mp4) y devuelve una copia ligera 360p a 1 fps
    CON audio mono liviano (16kHz, 32k) para enviarla a Gemini Vision
    sin saturar la RAM del VPS.

POST /cortar_tramo
    Recibe el video original (.mp4), y:
      - Opción A (varios tramos unidos): segmentos_json = '[{"inicio_seg": 10, "duracion_seg": 10}, ...]'
      - Opción B (un solo tramo): inicio_seg y duracion_seg.
    Devuelve un único .mp4 con los cortes unidos en orden.

GET /health
"""
import asyncio
import json
import math
import os
import random
import re
import shutil
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import edge_tts
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

app = FastAPI(title="video-engine", version="2.7.0")

W, H = 1080, 1920
BANNER_H = 300
MUSIC_VOLUME = 0.14
FONT_NAME = os.getenv("SUB_FONT", "DejaVu Sans")
FONTS_DIR = os.getenv("FONTS_DIR", "/usr/share/fonts")
MAX_SECONDS = int(os.getenv("MAX_SECONDS", "180"))
FFMPEG_THREADS = os.getenv("FFMPEG_THREADS", "2")
APP_DIR = Path(__file__).resolve().parent
OUTRO_FILE = APP_DIR / "sigueme.mp4"
_gate = asyncio.Semaphore(int(os.getenv("MAX_JOBS", "1")))

Palabra = Tuple[float, float, str]


async def run(cmd: List[str], cwd: Optional[str] = None) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(
            f"{cmd[0]} falló (código {proc.returncode}): "
            f"{err.decode(errors='ignore')[-1800:]}"
        )
    return out.decode(errors="ignore")


async def sondear(path: Path) -> dict:
    out = await run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(path),
        ]
    )
    data = json.loads(out)
    info = {"dur": float(data.get("format", {}).get("duration", 0) or 0), "has_audio": False}
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and "w" not in info:
            info["w"], info["h"] = int(s["width"]), int(s["height"])
            for sd in s.get("side_data_list", []) or []:
                if "rotation" in sd and abs(int(float(sd["rotation"]))) in (90, 270):
                    info["w"], info["h"] = info["h"], info["w"]
            if not info["dur"]:
                info["dur"] = float(s.get("duration", 0) or 0)
        elif s.get("codec_type") == "audio":
            info["has_audio"] = True
    return info


def _par(n: float) -> int:
    n = int(round(n))
    return n + (n % 2)


def guardar(up: UploadFile, destino: Path) -> None:
    with open(destino, "wb") as f:
        shutil.copyfileobj(up.file, f, 1024 * 1024)


async def sintetizar(texto: str, voz: str, velocidad: str, mp3: Path) -> List[Palabra]:
    try:
        com = edge_tts.Communicate(texto, voz, rate=velocidad, boundary="WordBoundary")
    except TypeError:
        com = edge_tts.Communicate(texto, voz, rate=velocidad)

    palabras: List[Palabra] = []
    with open(mp3, "wb") as f:
        async for ch in com.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                ini = ch["offset"] / 1e7
                palabras.append((ini, ini + ch["duration"] / 1e7, ch["text"]))
    if mp3.stat().st_size == 0:
        raise RuntimeError("edge-tts no devolvió audio (revisa la voz o la red del contenedor).")
    return palabras


def palabras_de_respaldo(guion: str, dur: float) -> List[Palabra]:
    ws = guion.split()
    if not ws:
        return []
    paso = dur / len(ws)
    return [(i * paso, (i + 1) * paso, w) for i, w in enumerate(ws)]


def _t(seg: float) -> str:
    cs = int(round(max(seg, 0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _limpio(txt: str) -> str:
    return re.sub(r"[{}\\\r\n]", " ", txt).strip()


def agrupar(palabras: List[Palabra], max_pal: int = 3, max_chars: int = 20) -> List[List[Palabra]]:
    grupos: List[List[Palabra]] = []
    actual: List[Palabra] = []
    for p in palabras:
        txt = p[2].strip()
        if not txt:
            continue
        largo = sum(len(x[2]) for x in actual) + len(actual) + len(txt)
        if actual and (len(actual) >= max_pal or largo > max_chars):
            grupos.append(actual)
            actual = []
        actual.append(p)
        if re.search(r"[.!?…]$", txt):
            grupos.append(actual)
            actual = []
    if actual:
        grupos.append(actual)
    return grupos


def construir_ass(
    palabras: List[Palabra],
    titulo: str,
    factor: float,
    dur_final: float,
    resaltar: bool = True,
) -> str:
    fs_titulo = 68 if len(titulo) <= 45 else 56 if len(titulo) <= 80 else 46
    cab = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {W}\nPlayResY: {H}\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Sub,{FONT_NAME},100,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
        "-1,0,0,0,100,100,0,0,1,11,0,5,70,70,0,1\n"
        f"Style: Banner,{FONT_NAME},{fs_titulo},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,"
        "-1,0,0,0,100,100,0,0,1,5,0,5,70,70,0,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    ev: List[str] = []

    if titulo.strip():
        ev.append(
            f"Dialogue: 0,{_t(0)},{_t(dur_final)},Banner,,0,0,0,,"
            f"{{\\an5\\pos({W // 2},{BANNER_H // 2})}}{_limpio(titulo)}"
        )

    tokens: List[Tuple[float, float, int, int]] = []
    grupos = agrupar(palabras)
    textos: List[List[str]] = []
    for gi, g in enumerate(grupos):
        textos.append([_limpio(p[2]).upper() for p in g])
        for pi, p in enumerate(g):
            tokens.append((p[0], p[1], gi, pi))

    pop = "{\\fscx112\\fscy112\\t(0,90,\\fscx100\\fscy100)}"
    for i, (ini, fin, gi, pi) in enumerate(tokens):
        nxt = tokens[i + 1][0] if i + 1 < len(tokens) else None
        fin_vis = nxt if (nxt is not None and nxt - fin < 0.6) else fin + 0.15
        ini_s = ini / factor
        fin_s = min(max(fin_vis / factor, ini_s + 0.08), dur_final)
        if ini_s >= dur_final:
            continue
        if resaltar:
            txt = " ".join(
                f"{{\\c&H00FFFF&}}{w}{{\\c&HFFFFFF&}}" if j == pi else w
                for j, w in enumerate(textos[gi])
            )
            if pi == 0:
                txt = pop + txt
        else:
            if pi != 0:
                continue
            txt = " ".join(textos[gi])
            fin_s = min(grupos[gi][-1][1] / factor + 0.15, dur_final)
        ev.append(f"Dialogue: 1,{_t(ini_s)},{_t(fin_s)},Sub,,0,0,0,,{txt}")

    return cab + "\n".join(ev) + "\n"


@dataclass
class Variante:
    idx: int
    velocidad: float
    zoom: float
    brillo: float
    contraste: float
    saturacion: float
    espejo: bool
    crf: int
    dx: int
    dy: int
    offset_musica: float


def _espaciado(n: int, lo: float, hi: float, rng: random.Random) -> List[float]:
    vals = [lo + (hi - lo) * ((i + rng.random()) / n) for i in range(n)]
    rng.shuffle(vals)
    return vals


def generar_variantes(n: int, permitir_espejo: bool, seed: str) -> List[Variante]:
    rng = random.Random(seed)
    vel = _espaciado(n, 0.97, 1.03, rng)
    zoom = _espaciado(n, 1.01, 1.05, rng)
    out = []
    for i in range(n):
        out.append(
            Variante(
                idx=i + 1,
                velocidad=round(vel[i], 4),
                zoom=round(zoom[i], 4),
                brillo=round(rng.uniform(-0.03, 0.03), 3),
                contraste=round(rng.uniform(0.97, 1.05), 3),
                saturacion=round(rng.uniform(0.96, 1.08), 3),
                espejo=bool(permitir_espejo and i % 2 == 1),
                crf=18,
                dx=rng.randint(-6, 6),
                dy=rng.randint(-6, 6),
                offset_musica=round(rng.uniform(0, 8), 2),
            )
        )
    return out


def construir_filtros(info: dict, v: Variante, T: float, hay_musica: bool,
                      modo: str, ass_name: str) -> str:
    s = v.velocidad
    eq = f"eq=brightness={v.brillo:.3f}:contrast={v.contraste:.3f}:saturation={v.saturacion:.3f}"
    flip = ",hflip" if v.espejo else ""

    if modo == "difuminado":
        fw = _par(W * v.zoom)
        vf = (
            f"[0:v]setpts=PTS/{s:.4f},fps=30{flip},split=2[a][b];"
            f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=30:6[bg];"
            f"[b]scale={fw}:-2:flags=lanczos,unsharp=5:5:0.6:3:3:0.3[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,{eq},format=yuv420p[v0];"
        )
    else:
        w, h = info["w"], info["h"]
        f = max(W * v.zoom / w, H * v.zoom / h)
        sw, sh = _par(math.ceil(w * f)), _par(math.ceil(h * f))
        cx = min(max((sw - W) // 2 + v.dx, 0), sw - W)
        cy = min(max((sh - H) // 2 + v.dy, 0), sh - H)
        vf = (
            f"[0:v]setpts=PTS/{s:.4f},fps=30{flip},scale={sw}:{sh}:flags=lanczos,"
            f"crop={W}:{H}:{cx}:{cy},unsharp=5:5:0.6:3:3:0.3,{eq},format=yuv420p[v0];"
        )

    vf += (
        f"[v0]drawbox=x=0:y=0:w=iw:h={BANNER_H}:color=black@0.6:t=fill,"
        f"ass=filename={ass_name}:fontsdir={FONTS_DIR}[vout];"
    )

    fmt = "aformat=sample_rates=44100:channel_layouts=stereo"
    if hay_musica:
        off = v.offset_musica
        fade_ini = max(T - 1.5, 0)
        af = (
            f"[1:a]apad=whole_dur={T:.3f},atrim=0:{T:.3f},asetpts=PTS-STARTPTS,{fmt}[voz];"
            f"[2:a]atrim={off:.3f}:{off + T:.3f},asetpts=PTS-STARTPTS,{fmt},"
            f"volume={MUSIC_VOLUME},afade=t=out:st={fade_ini:.3f}:d=1.5[mus];"
            "[voz][mus]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"alimiter=limit=0.95,atempo={s:.4f}[aout]"
        )
    else:
        af = (
            f"[1:a]apad=whole_dur={T:.3f},atrim=0:{T:.3f},asetpts=PTS-STARTPTS,{fmt},"
            f"atempo={s:.4f}[aout]"
        )
    return vf + af


async def pegar_outro(workdir: Path, video_principal: Path, outro: Path) -> Path:
    info_outro = await sondear(outro)
    outro_norm = workdir / "outro_norm.mp4"
    if info_outro.get("has_audio", False):
        cmd_norm = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(outro),
            "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-threads", FFMPEG_THREADS,
            str(outro_norm),
        ]
    else:
        cmd_norm = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(outro),
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-shortest",
            "-threads", FFMPEG_THREADS,
            str(outro_norm),
        ]
    await run(cmd_norm, cwd=str(workdir))

    lista_txt = workdir / f"concat_{video_principal.stem}.txt"
    lista_txt.write_text(
        f"file '{video_principal.name}'\nfile '{outro_norm.name}'\n",
        encoding="utf-8",
    )
    salida_final = workdir / f"{video_principal.stem}_final.mp4"
    try:
        await run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(lista_txt),
            "-c", "copy", "-movflags", "+faststart",
            str(salida_final),
        ], cwd=str(workdir))
    except RuntimeError:
        await run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(lista_txt),
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart", "-threads", FFMPEG_THREADS,
            str(salida_final),
        ], cwd=str(workdir))

    outro_norm.unlink(missing_ok=True)
    lista_txt.unlink(missing_ok=True)
    video_principal.unlink(missing_ok=True)
    shutil.move(str(salida_final), str(video_principal))
    return video_principal


async def renderizar(workdir: Path, info: dict, v: Variante, T: float, hay_musica: bool,
                     modo: str, titulo: str, palabras: List[Palabra], resaltar: bool) -> Path:
    s = v.velocidad
    dur_final = T / s
    ass_name = f"subs_{v.idx:02d}.ass"
    (workdir / ass_name).write_text(
        construir_ass(palabras, titulo, s, dur_final, resaltar), encoding="utf-8"
    )
    salida = f"video_v{v.idx:02d}.mp4"
    fc = construir_filtros(info, v, T, hay_musica, modo, ass_name)

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-stream_loop", "-1", "-i", "mudo.mp4",
           "-i", "voz.mp3"]
    if hay_musica:
        cmd += ["-stream_loop", "-1", "-i", "musica.mp3"]
    cmd += [
        "-filter_complex", fc,
        "-map", "[vout]", "-map", "[aout]",
        "-t", f"{dur_final:.3f}",
        "-c:v", "libx264", "-preset", "fast", "-crf", str(v.crf),
        "-pix_fmt", "yuv420p", "-r", "30", "-threads", FFMPEG_THREADS,
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100",
        "-movflags", "+faststart",
        "-map_metadata", "-1", "-map_chapters", "-1",
        "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
        salida,
    ]
    await run(cmd, cwd=str(workdir))
    video_path = workdir / salida

    if OUTRO_FILE.exists() and OUTRO_FILE.is_file():
        video_path = await pegar_outro(workdir, video_path, OUTRO_FILE)

    return video_path


@app.get("/health")
async def health():
    return {"ok": True, "outro_encontrado": OUTRO_FILE.exists()}


@app.post("/preparar_proxy")
async def preparar_proxy(video: UploadFile = File(...)):
    job = uuid.uuid4().hex[:8]
    workdir = Path(tempfile.mkdtemp(prefix=f"proxy_{job}_"))
    limpiar = BackgroundTask(shutil.rmtree, workdir, ignore_errors=True)
    try:
        async with _gate:
            src = workdir / "full.mp4"
            dst = workdir / f"proxy_{job}.mp4"
            await asyncio.to_thread(guardar, video, src)
            info = await sondear(src)
            await run([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(src),
                "-vf", "scale=-2:360,fps=1",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
                "-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k",
                "-threads", FFMPEG_THREADS,
                str(dst)
            ], cwd=str(workdir))
            src.unlink(missing_ok=True)
        return FileResponse(
            dst,
            media_type="video/mp4",
            filename=dst.name,
            headers={"X-Duracion-Total": f"{info.get('dur', 0):.2f}"},
            background=limpiar,
        )
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(500, f"Error creando proxy: {e}")


@app.post("/cortar_tramo")
async def cortar_tramo(
    video: UploadFile = File(...),
    inicio_seg: float = Form(0.0),
    duracion_seg: float = Form(25.0),
    segmentos_json: str = Form(""),
):
    job = uuid.uuid4().hex[:8]
    workdir = Path(tempfile.mkdtemp(prefix=f"cut_{job}_"))
    limpiar = BackgroundTask(shutil.rmtree, workdir, ignore_errors=True)
    try:
        async with _gate:
            src = workdir / "full.mp4"
            dst = workdir / f"corte_{job}.mp4"
            await asyncio.to_thread(guardar, video, src)

            segmentos = []
            if segmentos_json and segmentos_json.strip():
                try:
                    parsed = json.loads(segmentos_json)
                    if isinstance(parsed, list):
                        for s in parsed:
                            ini = max(float(s.get("inicio_seg", s.get("inicio", 0))), 0.0)
                            dur = max(float(s.get("duracion_seg", s.get("duracion", 10))), 2.0)
                            segmentos.append((ini, dur))
                except Exception:
                    segmentos = []

            if not segmentos:
                segmentos = [(max(inicio_seg, 0.0), max(duracion_seg, 2.0))]

            partes: List[Path] = []
            for idx, (ini, dur) in enumerate(segmentos):
                p = workdir / f"part_{idx:02d}.mp4"
                try:
                    await run([
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{ini:.3f}",
                        "-i", str(src),
                        "-t", f"{dur:.3f}",
                        "-c", "copy", "-avoid_negative_ts", "1",
                        str(p)
                    ], cwd=str(workdir))
                except RuntimeError:
                    await run([
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-ss", f"{ini:.3f}",
                        "-i", str(src),
                        "-t", f"{dur:.3f}",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                        "-an", "-threads", FFMPEG_THREADS,
                        str(p)
                    ], cwd=str(workdir))
                partes.append(p)

            if len(partes) == 1:
                shutil.move(str(partes[0]), str(dst))
            else:
                lista_txt = workdir / "concat.txt"
                lista_txt.write_text(
                    "\n".join(f"file '{p.name}'" for p in partes) + "\n",
                    encoding="utf-8",
                )
                try:
                    await run([
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0", "-i", str(lista_txt),
                        "-c", "copy",
                        str(dst)
                    ], cwd=str(workdir))
                except RuntimeError:
                    await run([
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0", "-i", str(lista_txt),
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                        "-an", "-threads", FFMPEG_THREADS,
                        str(dst)
                    ], cwd=str(workdir))

            src.unlink(missing_ok=True)
        return FileResponse(
            dst,
            media_type="video/mp4",
            filename=dst.name,
            background=limpiar,
        )
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(500, f"Error cortando tramo: {e}")


@app.post("/editar_avanzado")
async def editar_avanzado(
    video: UploadFile = File(..., description="Clip crudo .mp4"),
    musica: Optional[UploadFile] = File(None, description="Música de fondo .mp3 (opcional)"),
    guion: str = Form(...),
    titulo_superior: str = Form(""),
    voz: str = Form("es-MX-JorgeNeural"),
    velocidad: str = Form("+22%"),
    variantes: int = Form(1),
    permitir_espejo: bool = Form(False),
    modo_encuadre: str = Form("difuminado", description="relleno | difuminado"),
    ajustar_a: str = Form("locucion", description="locucion | video"),
    resaltar_palabra: bool = Form(True),
):
    if not 1 <= variantes <= 20:
        raise HTTPException(422, "variantes debe estar entre 1 y 20")
    if not re.fullmatch(r"[+-]\d{1,3}%", velocidad.strip()):
        raise HTTPException(422, "velocidad debe verse como '+22%' o '-5%'")
    if not re.fullmatch(r"[a-z]{2,3}-[A-Z]{2}-\w+", voz.strip()):
        raise HTTPException(422, "voz inválida, ej. es-MX-JorgeNeural")
    if modo_encuadre not in ("relleno", "difuminado"):
        raise HTTPException(422, "modo_encuadre: relleno | difuminado")
    if ajustar_a not in ("locucion", "video"):
        raise HTTPException(422, "ajustar_a: locucion | video")
    if not guion.strip():
        raise HTTPException(422, "guion vacío")

    job = uuid.uuid4().hex[:8]
    workdir = Path(tempfile.mkdtemp(prefix=f"ve_{job}_"))
    limpiar = BackgroundTask(shutil.rmtree, workdir, ignore_errors=True)

    try:
        async with _gate:
            hay_musica = bool(musica and musica.filename)
            await asyncio.to_thread(guardar, video, workdir / "crudo.mp4")
            if hay_musica:
                await asyncio.to_thread(guardar, musica, workdir / "musica.mp3")

            try:
                await run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                           "-i", "crudo.mp4", "-an", "-c:v", "copy",
                           "-map_metadata", "-1", "mudo.mp4"], cwd=str(workdir))
            except RuntimeError:
                await run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                           "-i", "crudo.mp4", "-an", "-c:v", "libx264", "-preset", "ultrafast",
                           "-crf", "18", "-map_metadata", "-1", "mudo.mp4"], cwd=str(workdir))

            info = await sondear(workdir / "mudo.mp4")
            if "w" not in info or info["dur"] <= 0:
                raise RuntimeError("No se pudo leer el video de entrada.")

            palabras = await sintetizar(guion, voz.strip(), velocidad.strip(), workdir / "voz.mp3")
            dur_voz = (await sondear(workdir / "voz.mp3"))["dur"]
            if not palabras:
                palabras = palabras_de_respaldo(guion, dur_voz)

            T = dur_voz + 0.5 if ajustar_a == "locucion" else info["dur"]
            T = min(T, MAX_SECONDS)

            lista = generar_variantes(variantes, permitir_espejo, seed=job)
            archivos: List[Path] = []
            for v in lista:
                archivos.append(
                    await renderizar(workdir, info, v, T, hay_musica, modo_encuadre,
                                     titulo_superior, palabras, resaltar_palabra)
                )

            zip_path = workdir / f"variantes_{job}.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
                for a in archivos:
                    z.write(a, arcname=a.name)

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=zip_path.name,
            headers={"X-Variantes": str(len(archivos)), "X-Duracion-Fuente": f"{T:.2f}"},
            background=limpiar,
        )
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(500, f"Error procesando el video: {e}")


@app.post("/variantes_capcut")
async def variantes_capcut(
    video: UploadFile = File(...),
    cantidad: int = Form(10),
    prefijo: str = Form("GTA_v"),
):
    if not 1 <= cantidad <= 20:
        raise HTTPException(422, "cantidad debe estar entre 1 y 20")

    job = uuid.uuid4().hex[:8]
    workdir = Path(tempfile.mkdtemp(prefix=f"capcut_{job}_"))
    limpiar = BackgroundTask(shutil.rmtree, workdir, ignore_errors=True)

    try:
        async with _gate:
            input_path = workdir / "original.mp4"
            await asyncio.to_thread(guardar, video, input_path)
            info = await sondear(input_path)
            has_audio = info.get("has_audio", False)

            rng = random.Random(job)
            zip_path = workdir / f"variantes_{job}.zip"

            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
                for i in range(1, cantidad + 1):
                    vel = round(rng.uniform(0.988, 1.012), 4)
                    pts = round(1.0 / vel, 5)
                    brillo = round(rng.uniform(-0.012, 0.012), 4)
                    contraste = round(rng.uniform(0.988, 1.012), 4)
                    saturacion = round(rng.uniform(0.988, 1.012), 4)
                    vol_db = round(rng.uniform(-0.3, 0.3), 2)

                    out_name = f"{prefijo}{i:02d}.mp4"
                    out_path = workdir / out_name
                    vf = f"setpts={pts}*PTS,eq=brightness={brillo}:contrast={contraste}:saturation={saturacion}"

                    if has_audio:
                        cmd = [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(input_path),
                            "-vf", vf,
                            "-af", f"atempo={vel},volume={vol_db}dB",
                            "-c:v", "libx264", "-crf", "19", "-preset", "veryfast",
                            "-pix_fmt", "yuv420p", "-threads", FFMPEG_THREADS,
                            "-c:a", "aac", "-b:a", "160k",
                            "-map_metadata", "-1", "-map_chapters", "-1",
                            "-fflags", "+bitexact",
                            "-movflags", "+faststart",
                            str(out_path),
                        ]
                    else:
                        cmd = [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(input_path),
                            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                            "-vf", vf,
                            "-c:v", "libx264", "-crf", "19", "-preset", "veryfast",
                            "-pix_fmt", "yuv420p", "-threads", FFMPEG_THREADS,
                            "-c:a", "aac", "-b:a", "128k",
                            "-shortest",
                            "-map_metadata", "-1", "-map_chapters", "-1",
                            "-fflags", "+bitexact",
                            "-movflags", "+faststart",
                            str(out_path),
                        ]

                    await run(cmd, cwd=str(workdir))
                    zf.write(out_path, arcname=out_name)
                    out_path.unlink(missing_ok=True)

            input_path.unlink(missing_ok=True)

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=zip_path.name,
            background=limpiar,
        )
    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(500, f"Error generando variantes CapCut: {e}")
