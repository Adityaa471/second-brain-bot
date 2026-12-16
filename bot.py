import os
import json
import asyncio
import tempfile
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import google.generativeai as genai
from dotenv import load_dotenv
from supabase import create_client, Client
from telegram import Update
from telegram.ext import Application, MessageHandler, CommandHandler, ContextTypes, filters

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))  # Security: Sirf tum use kar sako

genai.configure(api_key=GEMINI_API_KEY)
chat_model = genai.GenerativeModel("gemini-3.5-flash-lite")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


def get_embedding(text: str) -> list[float]:
    res = genai.embed_content(
        model="models/gemini-embedding-001",
        content=text,
        task_type="retrieval_document",
        output_dimensionality=768
    )
    return res["embedding"]


def is_authorized(update: Update) -> bool:
    if ALLOWED_USER_ID == 0:
        return True
    return update.effective_user.id == ALLOWED_USER_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text(
        "Ready hoon! Mujhe koi bhi link, note, photo, 1-2 min ka video, ya shopping list bhej do. "
        "Baad mein bas pooch lena!"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return

    user_text = update.message.text
    print(f"📩 Message mila: {user_text}", flush=True)

    # Turant feedback bhej do taaki pata chale bot active hai
    status_msg = await update.message.reply_text("⏳ Soch raha hoon...")

    # Intent classification via Gemini
    prompt = f"""
    Classify this message into one JSON action for a personal assistant bot.
    Message: "{user_text}"

    Possible actions:
    1. "save_memory" -> user wants to save a link, reel, note, or idea.
    2. "add_list" -> user is adding items to a shopping/to-do list.
    3. "mark_done" -> user says they bought/finished items from the list.
    4. "get_list" -> user asks what is on the shopping/to-do list.
    5. "query_memory" -> user is asking a question about previously saved links, notes, photos, or videos.

    Return ONLY valid JSON with this structure:
    {{
      "action": "save_memory|add_list|mark_done|get_list|query_memory",
      "title": "short title if save_memory",
      "summary": "clean summary of note/link if save_memory",
      "url": "url if present else null",
      "category": "category like AI Tool, Study, Recipe, General",
      "items": ["item1", "item2"]
    }}
    """

    try:
        resp = await asyncio.to_thread(
            chat_model.generate_content,
            prompt,
            request_options={"timeout": 30}
        )
        raw = resp.text.strip().removeprefix("```json").removesuffix("```").strip()
    except Exception as e:
        print(f"❌ Gemini error: {e}", flush=True)
        await status_msg.edit_text(f"Gemini error aa gaya: {e}")
        return

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = {"action": "query_memory"}

    action = data.get("action")

    try:
        if action == "save_memory":
            summary = data.get("summary") or user_text
            emb = await asyncio.to_thread(
                get_embedding,
                f"{data.get('title', '')} {summary} {data.get('category', '')}"
            )
            await asyncio.to_thread(
                lambda: supabase.table("memories").insert({
                    "content_type": "link" if data.get("url") else "note",
                    "title": data.get("title", "Saved Note"),
                    "summary": summary,
                    "url": data.get("url"),
                    "category": data.get("category", "General"),
                    "embedding": emb
                }).execute()
            )
            await status_msg.edit_text(
                f"✅ Save kar liya!\nTitle: {data.get('title')}\nCategory: {data.get('category')}"
            )

        elif action == "add_list":
            items = data.get("items", [])
            if not items:
                await status_msg.edit_text("Koi item samajh nahi aaya, dubara bol do.")
                return
            for item in items:
                await asyncio.to_thread(
                    lambda i=item: supabase.table("shopping_list").insert({"item": i, "status": "pending"}).execute()
                )
            await status_msg.edit_text("✅ List mein add kar diya:\n- " + "\n- ".join(items))

        elif action == "mark_done":
            items = data.get("items", [])
            for item in items:
                await asyncio.to_thread(
                    lambda i=item: supabase.table("shopping_list").update({"status": "done"}).ilike("item", f"%{i}%").execute()
                )
            await status_msg.edit_text("✅ Done mark kar diya: " + ", ".join(items))

        elif action == "get_list":
            res = await asyncio.to_thread(
                lambda: supabase.table("shopping_list").select("item").eq("status", "pending").execute()
            )
            if not res.data:
                await status_msg.edit_text("Abhi list khaali hai!")
            else:
                lines = "\n".join([f"- {row['item']}" for row in res.data])
                await status_msg.edit_text(f"🛒 Ye saman lena hai:\n{lines}")

        else:  # query_memory
            q_emb = await asyncio.to_thread(get_embedding, user_text)
            res = await asyncio.to_thread(
                lambda: supabase.rpc("match_memories", {
                    "query_embedding": q_emb,
                    "match_threshold": 0.35,
                    "match_count": 5
                }).execute()
            )

            if not res.data:
                await status_msg.edit_text("Mujhe isse milta-julta kuch saved nahi mila.")
                return

            context_str = "\n\n".join([
                f"[{m['content_type']}] {m['title']} ({m['category']}): {m['summary']} | URL: {m['url']}"
                for m in res.data
            ])
            reply_prompt = f"""
            You are a helpful WhatsApp-style personal assistant speaking in casual Hinglish.
            User asked: "{user_text}"
            Here are the relevant saved memories:
            {context_str}

            Answer clearly and concisely based only on these saved memories.
            """
            ans_resp = await asyncio.to_thread(
                chat_model.generate_content,
                reply_prompt,
                request_options={"timeout": 30}
            )
            await status_msg.edit_text(ans_resp.text)

            # Agar top match koi photo ya video hai, toh wo bhi wapas bhej do
            top = res.data[0]
            if top.get("telegram_file_id"):
                if top["content_type"] == "photo":
                    await update.message.reply_photo(photo=top["telegram_file_id"], caption=top["title"])
                elif top["content_type"] == "video":
                    await update.message.reply_video(video=top["telegram_file_id"], caption=top["title"])

    except Exception as e:
        print(f"❌ DB/Embedding error: {e}", flush=True)
        await status_msg.edit_text(f"Error aa gaya: {e}")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    status_msg = await update.message.reply_text("⏳ Photo dekh kar save kar raha hoon...")

    photo = update.message.photo[-1]
    file_id = photo.file_id
    caption = update.message.caption or ""
    tg_file = await photo.get_file()

    try:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(tmp_path)

        uploaded = await asyncio.to_thread(genai.upload_file, tmp_path)
        desc_resp = await asyncio.to_thread(
            chat_model.generate_content,
            [
                uploaded,
                f"Describe this image briefly for future search. User note: '{caption}'. Include a short title."
            ],
            request_options={"timeout": 45}
        )
        desc = desc_resp.text
        os.remove(tmp_path)

        emb = await asyncio.to_thread(get_embedding, f"{desc} {caption}")
        await asyncio.to_thread(
            lambda: supabase.table("memories").insert({
                "content_type": "photo",
                "title": caption if caption else "Saved Photo",
                "summary": desc,
                "telegram_file_id": file_id,
                "category": "Photo",
                "embedding": emb
            }).execute()
        )
        await status_msg.edit_text(f"✅ Photo save ho gayi!\nSummary: {desc[:200]}")
    except Exception as e:
        print(f"❌ Photo error: {e}", flush=True)
        await status_msg.edit_text(f"Photo save karne mein error: {e}")


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    status_msg = await update.message.reply_text("⏳ Video analyze kar raha hoon, 20-30 second lag sakte hain...")

    video = update.message.video
    file_id = video.file_id
    caption = update.message.caption or ""
    tg_file = await video.get_file()

    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(tmp_path)

        uploaded = await asyncio.to_thread(genai.upload_file, tmp_path)
        desc_resp = await asyncio.to_thread(
            chat_model.generate_content,
            [
                uploaded,
                f"Summarize what is happening and spoken in this video in 2-3 lines for future search. User note: '{caption}'."
            ],
            request_options={"timeout": 60}
        )
        desc = desc_resp.text
        os.remove(tmp_path)

        emb = await asyncio.to_thread(get_embedding, f"{desc} {caption}")
        await asyncio.to_thread(
            lambda: supabase.table("memories").insert({
                "content_type": "video",
                "title": caption if caption else "Saved Video",
                "summary": desc,
                "telegram_file_id": file_id,
                "category": "Video",
                "embedding": emb
            }).execute()
        )
        await status_msg.edit_text(f"✅ Video save ho gaya!\nSummary: {desc}")
    except Exception as e:
        print(f"❌ Video error: {e}", flush=True)
        await status_msg.edit_text(f"Video save karne mein error: {e}")


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")


def run_health_server():
    server = HTTPServer(
        ("0.0.0.0", int(os.environ.get("PORT", 10000))),
        HealthHandler
    )
    server.serve_forever()


def main():
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = Application.builder().token(TELEGRAM_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VIDEO, handle_video))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    print("Second Brain Bot chal raha hai...", flush=True)
    threading.Thread(target=run_health_server, daemon=True).start()
    app.run_polling()


if __name__ == "__main__":
    main()