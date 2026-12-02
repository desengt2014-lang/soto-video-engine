import os
import uuid
import subprocess
import edge_tts
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.responses import FileResponse

app = FastAPI()
TMP_DIR = "/tmp/videos"
os.makedirs(TMP_DIR, exist_ok=True)

@app.get("/health")
def health():
    return {"status": "ok", "ffmpeg": "ready"}

@app.post("/editar_crudo")
async def editar_crudo(
    file: UploadFile = File(...),
    titulo: str = Form(""),
    recorte_inicio: float = Form(1.5),
    variacion: int = Form(1)
):
    job_id = str(uuid.uuid4())[:8]
    in_path = f"{TMP_DIR}/in_{job_id}.mp4"
    out_path = f"{TMP_DIR}/out_{job_id}.mp4"

    with open(in_path, "wb") as f:
        f.write(await file.read())

    texto_limpio = titulo.replace("'", "").replace(":", "").upper()[:42]
    brillo = round(0.002 * (variacion % 10), 4)
    contraste = round(1.0 + (0.002 * (variacion % 10)), 4)

    filtros = (
        f"scale=1080:1920:force_original_aspect_ratio=increase,"
        f"crop=1080:1920,"
        f"eq=brightness={brillo}:contrast={contraste}"
    )

    if texto_limpio:
        filtros += (
            f",drawbox=x=50:y=160:w=980:h=140:color=black@0.7:t=fill"
            f",drawtext=text='{texto_limpio}':fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            f":fontcolor=white:fontsize=44:x=(w-text_w)/2:y=210"
        )

    cmd = [
        "ffmpeg", "-y",
        "-ss", str(recorte_inicio),
        "-i", in_path,
        "-vf", filtros,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        out_path
    ]
    subprocess.run(cmd, check=True)
    os.remove(in_path)

    return FileResponse(out_path, media_type="video/mp4", filename=f"editado_{job_id}.mp4")

@app.post("/imagen_a_reel")
async def imagen_a_reel(
    file: UploadFile = File(...),
    guion: str = Form(...),
    titulo: str = Form(""),
    voz: str = Form("es-EC-LuisNeural")
):
    job_id = str(uuid.uuid4())[:8]
    img_path = f"{TMP_DIR}/img_{job_id}.jpg"
    audio_path = f"{TMP_DIR}/voz_{job_id}.mp3"
    out_path = f"{TMP_DIR}/reel_{job_id}.mp4"

    with open(img_path, "wb") as f:
        f.write(await file.read())

    communicate = edge_tts.Communicate(guion, voz)
    await communicate.save(audio_path)

    texto_limpio = titulo.replace("'", "").replace(":", "").upper()[:40]
    filtros = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,zoompan=z='min(zoom+0.0012,1.15)':d=300:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920"

    if texto_limpio:
        filtros += (
            f",drawbox=x=50:y=160:w=980:h=140:color=black@0.7:t=fill"
            f",drawtext=text='{texto_limpio}':fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
            f":fontcolor=white:fontsize=44:x=(w-text_w)/2:y=210"
        )

    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", img_path,
        "-i", audio_path,
        "-vf", filtros,
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest",
        out_path
    ]
    subprocess.run(cmd, check=True)
    os.remove(img_path)
    os.remove(audio_path)

    return FileResponse(out_path, media_type="video/mp4", filename=f"reel_{job_id}.mp4")
