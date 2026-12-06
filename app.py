import base64
import json
import time

import requests
import streamlit as st
from google import genai
from google.genai import types
from PIL import Image

st.set_page_config(page_title="Diecast Content Factory", page_icon="🚗")
st.title("🚗 Diecast Content Factory AI + Auto Video")

# ---------------------------------------------------------------------------
# 1. API key & konfigurasi (error ramah bila secret belum diisi)
# ---------------------------------------------------------------------------
REQUIRED = ["GEMINI_API_KEY", "IMGBB_API_KEY", "LUMA_API_KEY"]
missing = [k for k in REQUIRED if k not in st.secrets]
if missing:
    st.error(f"Secret belum diisi di Streamlit: {', '.join(missing)}")
    st.stop()

GEMINI_KEY = st.secrets["GEMINI_API_KEY"]
IMGBB_KEY = st.secrets["IMGBB_API_KEY"]
LUMA_KEY = st.secrets["LUMA_API_KEY"]
# Nama model bisa diganti dari Secrets tanpa ubah kode.
# Bila model pertama tidak tersedia (404), otomatis dicoba model berikutnya.
GEMINI_MODELS = [m for m in [st.secrets.get("GEMINI_MODEL"),
                             "gemini-3.8-flash", "gemini-3.6-flash",
                             "gemini-3.5-flash-lite"] if m]

LUMA_BASE = "https://api.lumalabs.ai/dream-machine/v1/generations"
LUMA_HEADERS = {
    "Authorization": f"Bearer {LUMA_KEY}",
    "Content-Type": "application/json",
    "Accept": "application/json",
}
POLL_INTERVAL = 8      # detik
POLL_TIMEOUT = 600     # maksimal 10 menit menunggu video


@st.cache_resource
def get_gemini_client():
    return genai.Client(api_key=GEMINI_KEY)


# ---------------------------------------------------------------------------
# 2. Fungsi pembantu
# ---------------------------------------------------------------------------
def analyze_diecast(image: Image.Image, scale_hint: str) -> dict:
    """Gemini mengembalikan JSON terstruktur, bukan teks bebas."""
    prompt = f"""
Anda adalah kolektor diecast profesional dan pakar SEO YouTube (pasar Indonesia).
Analisis foto diecast ini. Petunjuk skala dari pengguna: {scale_hint}.
Jika brand/model tidak yakin, tulis tebakan terbaik dan set "confidence" rendah.
Jawab HANYA dalam JSON dengan kunci:
{{
  "brand": "", "model": "", "series": "", "scale": "", "color": "",
  "confidence": "tinggi|sedang|rendah",
  "titles": ["", ""],
  "description": "deskripsi review SEO 150-250 kata, bahasa Indonesia",
  "hashtags": ["#..."],
  "shorts_caption": "caption pendek untuk YouTube Shorts/TikTok",
  "video_prompt": "prompt bahasa Inggris untuk video sinematik, sebut warna & bentuk mobil, gerakan kamera halus, tanpa teks/logo baru"
}}
hashtags berisi tepat 10 item.
"""
    resp, last_err = None, None
    for model_name in GEMINI_MODELS:
        # Coba tiap model hingga 3x; jeda makin lama bila server sedang sibuk
        for attempt in range(3):
            try:
                resp = get_gemini_client().models.generate_content(
                    model=model_name,
                    contents=[image, prompt],
                    config=types.GenerateContentConfig(response_mime_type="application/json"),
                )
                st.session_state["gemini_model_used"] = model_name
                break
            except Exception as e:
                last_err = e
                msg = str(e)
                if "404" in msg or "NOT_FOUND" in msg:
                    break  # model tidak tersedia → langsung ke model berikutnya
                if any(c in msg for c in ("503", "UNAVAILABLE", "429",
                                          "RESOURCE_EXHAUSTED", "500", "INTERNAL")):
                    time.sleep(2 * (attempt + 1))  # 2s, 4s, 6s
                    continue  # server sibuk/limit → ulangi
                raise  # error lain (mis. kunci API salah) → tampilkan
        if resp is not None:
            break
    if resp is None:
        raise RuntimeError(f"Semua model Gemini gagal ({', '.join(GEMINI_MODELS)}): {last_err}")
    if not resp.text:
        raise RuntimeError("Gemini tidak mengembalikan teks (mungkin diblokir filter).")
    return json.loads(resp.text)


def upload_to_imgbb(file_bytes: bytes, expire_seconds: int = 3600) -> str:
    """Upload ke ImgBB; foto otomatis terhapus setelah expire_seconds."""
    resp = requests.post(
        "https://api.imgbb.com/1/upload",
        data={
            "key": IMGBB_KEY,
            "image": base64.b64encode(file_bytes).decode("utf-8"),
            "expiration": expire_seconds,
        },
        timeout=60,
    )
    data = resp.json()
    if resp.status_code != 200 or not data.get("success"):
        raise RuntimeError(f"ImgBB gagal: {data.get('error', resp.text)}")
    return data["data"]["url"]


def start_luma(image_url: str, prompt: str, aspect: str, loop: bool,
               resolution: str, duration: str) -> str:
    payload = {
        "model": "ray-2",
        "prompt": prompt,
        "aspect_ratio": aspect,
        "loop": loop,
        "resolution": resolution,
        "duration": duration,
        "keyframes": {"frame0": {"type": "image", "url": image_url}},
    }
    resp = requests.post(LUMA_BASE, json=payload, headers=LUMA_HEADERS, timeout=60)
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Luma API menolak ({resp.status_code}): {resp.text}")
    return resp.json()["id"]


def wait_luma(gen_id: str, status_box) -> str:
    start = time.time()
    errors = 0
    while time.time() - start < POLL_TIMEOUT:
        time.sleep(POLL_INTERVAL)
        try:
            r = requests.get(f"{LUMA_BASE}/{gen_id}", headers=LUMA_HEADERS, timeout=30)
            r.raise_for_status()
            data = r.json()
        except requests.RequestException as e:
            errors += 1
            if errors >= 5:
                raise RuntimeError(f"Gagal cek status Luma 5x berturut-turut: {e}")
            continue
        errors = 0
        state = data.get("state")
        elapsed = int(time.time() - start)
        status_box.info(f"Status Luma: **{state}** · {elapsed} detik berjalan…")
        if state == "completed":
            return data["assets"]["video"]
        if state == "failed":
            raise RuntimeError(f"Luma gagal: {data.get('failure_reason', 'tanpa alasan')}")
    raise TimeoutError(f"Video belum selesai setelah {POLL_TIMEOUT // 60} menit. "
                       f"ID generasi: {gen_id}")


def render_analysis(a: dict):
    st.subheader(f"{a.get('brand', '?')} — {a.get('model', '?')}")
    st.caption(f"Seri: {a.get('series') or '-'} · Skala: {a.get('scale') or '-'} · "
               f"Warna: {a.get('color') or '-'} · Keyakinan: {a.get('confidence', '-')} · "
               f"Model: {st.session_state.get('gemini_model_used', '-')}")
    if a.get("confidence") == "rendah":
        st.warning("Identifikasi kurang yakin — cek ulang brand/model sebelum upload.")
    st.markdown("**Pilihan judul**")
    for t in a.get("titles", []):
        st.code(t, language=None)
    st.markdown("**Deskripsi**")
    st.code(a.get("description", ""), language=None)
    st.markdown("**Hashtag**")
    st.code(" ".join(a.get("hashtags", [])), language=None)
    st.markdown("**Caption Shorts/TikTok**")
    st.code(a.get("shorts_caption", ""), language=None)

    txt = (f"{a.get('brand')} {a.get('model')}\n\nJUDUL:\n" + "\n".join(a.get("titles", []))
           + f"\n\nDESKRIPSI:\n{a.get('description', '')}\n\n"
           + " ".join(a.get("hashtags", [])))
    st.download_button("⬇️ Unduh teks SEO (.txt)", txt, file_name="seo_diecast.txt")


# ---------------------------------------------------------------------------
# 3. UI
# ---------------------------------------------------------------------------
if "result" not in st.session_state:
    st.session_state.result = {}

with st.sidebar:
    st.header("Pengaturan video")
    scale_hint = st.selectbox("Skala diecast", ["1/64", "1/43", "1/24", "1/18", "Tidak tahu"])
    aspect = st.selectbox("Rasio", ["9:16", "16:9", "1:1"],
                          help="9:16 untuk Shorts/Reels/TikTok, 16:9 untuk video YouTube biasa")
    resolution = st.selectbox("Resolusi", ["540p", "720p", "1080p"], index=1)
    duration = st.selectbox("Durasi", ["5s", "9s"])
    loop = st.checkbox("Video looping", value=True)
    st.caption("Resolusi & durasi lebih tinggi = biaya kredit Luma lebih besar.")

uploaded_file = st.file_uploader("Pilih foto diecast (JPG/PNG)...", type=["jpg", "jpeg", "png"])

if uploaded_file is not None:
    file_bytes = uploaded_file.getvalue()
    image = Image.open(uploaded_file).convert("RGB")
    st.image(image, caption="Foto diecast berhasil diunggah")

    # Reset hasil bila foto berganti
    file_key = f"{uploaded_file.name}-{len(file_bytes)}"
    if st.session_state.result.get("file_key") != file_key:
        st.session_state.result = {"file_key": file_key}
    res = st.session_state.result

    col1, col2 = st.columns(2)

    # --- Langkah A: teks SEO (murah, bisa diulang) ---
    if col1.button("1️⃣ Generate Teks SEO", use_container_width=True):
        with st.spinner("Menganalisis foto & membuat teks SEO..."):
            try:
                res["analysis"] = analyze_diecast(image, scale_hint)
            except Exception as e:
                st.error(f"Gagal membuat teks: {e}")

    if "analysis" in res:
        render_analysis(res["analysis"])
        res["video_prompt"] = st.text_area(
            "Prompt video (boleh diedit sebelum generate)",
            value=res.get("video_prompt") or res["analysis"].get("video_prompt", ""),
        )

    # --- Langkah B–D: video (mahal, tombol terpisah) ---
    if col2.button("2️⃣ Generate Video", use_container_width=True,
                   disabled="analysis" not in res,
                   help="Generate teks SEO dulu agar prompt video sesuai mobilnya"):
        status_box = st.empty()
        try:
            with st.spinner("Membuat tautan gambar sementara (ImgBB)..."):
                public_url = upload_to_imgbb(file_bytes)
            with st.spinner("Mengirim permintaan ke Luma AI..."):
                gen_id = start_luma(public_url, res["video_prompt"], aspect, loop,
                                    resolution, duration)
                res["gen_id"] = gen_id
            res["video_url"] = wait_luma(gen_id, status_box)
            status_box.empty()
        except Exception as e:
            status_box.empty()
            st.error(str(e))

    if res.get("video_url"):
        st.success("🔥 Video Sinematik Berhasil Dibuat!")
        st.video(res["video_url"])
        if "video_bytes" not in res:
            try:
                res["video_bytes"] = requests.get(res["video_url"], timeout=120).content
            except requests.RequestException:
                res["video_bytes"] = None
        if res.get("video_bytes"):
            st.download_button("⬇️ Unduh video (.mp4)", res["video_bytes"],
                               file_name="diecast_cinematic.mp4", mime="video/mp4")
        st.caption("Link video dari Luma bisa kedaluwarsa — unduh dan simpan sendiri.")
