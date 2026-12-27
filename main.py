
import os, logging, random
import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

logging.basicConfig(level=logging.INFO)
BOT_TOKEN=os.environ["BOT_TOKEN"]
GEMINI_API_KEY=os.environ.get("GEMINI_API_KEY","")
GEMINI_MODEL=os.environ.get("GEMINI_MODEL","gemini-2.5-flash")
# NEON_DATABASE_URL keyin qo'shiladi, hozir kerak emas

USERS={}  # kesh; Neon ulansa baza asosiy bo'ladi

# ---------- NEON POSTGRESQL (ixtiyoriy: URL bo'lsa ishlaydi) ----------
NEON_URL=os.environ.get("NEON_DATABASE_URL","")
Session=None
if NEON_URL:
    from sqlalchemy import BigInteger, String, Integer, Text, DateTime, func, select, delete
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
    from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
    _url=NEON_URL.replace("postgresql://","postgresql+asyncpg://").replace("sslmode=require","ssl=require")
    if "ssl=require" not in _url: _url+=("&" if "?" in _url else "?")+"ssl=require"
    engine=create_async_engine(_url,pool_pre_ping=True,connect_args={"statement_cache_size":0})
    Session=async_sessionmaker(engine,expire_on_commit=False)
    class Base(DeclarativeBase): pass
    class DBUser(Base):
        __tablename__="users"
        id:Mapped[int]=mapped_column(primary_key=True)
        telegram_id:Mapped[int]=mapped_column(BigInteger,unique=True,index=True)
        username:Mapped[str|None]=mapped_column(String(64))
        full_name:Mapped[str|None]=mapped_column(String(255))
        language:Mapped[str]=mapped_column(String(10),default="uz")
        subscription_type:Mapped[str]=mapped_column(String(20),default="free")
        created_at=mapped_column(DateTime(timezone=True),server_default=func.now())
        updated_at=mapped_column(DateTime(timezone=True),server_default=func.now(),onupdate=func.now())
    class DBProfile(Base):
        __tablename__="user_profiles"
        id:Mapped[int]=mapped_column(primary_key=True)
        user_id:Mapped[int]=mapped_column(index=True,unique=True)
        current_level:Mapped[str|None]=mapped_column(String(10))
        learning_goal:Mapped[str|None]=mapped_column(String(100))
        profile_json:Mapped[dict]=mapped_column(JSONB,default=dict)
    class DBProgress(Base):
        __tablename__="user_progress"
        id:Mapped[int]=mapped_column(primary_key=True)
        user_id:Mapped[int]=mapped_column(index=True,unique=True)
        xp:Mapped[int]=mapped_column(Integer,default=0)
        learned_words:Mapped[int]=mapped_column(Integer,default=0)
        completed_lessons:Mapped[int]=mapped_column(Integer,default=0)
        tests_done:Mapped[int]=mapped_column(Integer,default=0)
        current_streak:Mapped[int]=mapped_column(Integer,default=0)
        last_activity=mapped_column(DateTime(timezone=True),server_default=func.now(),onupdate=func.now())
    class DBMessage(Base):
        __tablename__="ai_messages"
        id:Mapped[int]=mapped_column(primary_key=True)
        user_id:Mapped[int]=mapped_column(index=True)
        role:Mapped[str]=mapped_column(String(20))
        message:Mapped[str]=mapped_column(Text)
        created_at=mapped_column(DateTime(timezone=True),server_default=func.now())

async def db_init():
    if Session:
        async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)
        logging.info("Neon ulandi, jadvallar tayyor")

async def load_user(uid):
    if uid in USERS or not Session: return
    try:
        async with Session() as s:
            u=(await s.execute(select(DBUser).where(DBUser.telegram_id==uid))).scalar_one_or_none()
            if not u: return
            prof=(await s.execute(select(DBProfile).where(DBProfile.user_id==u.id))).scalar_one_or_none()
            prog=(await s.execute(select(DBProgress).where(DBProgress.user_id==u.id))).scalar_one_or_none()
            msgs=(await s.execute(select(DBMessage).where(DBMessage.user_id==u.id).order_by(DBMessage.id.desc()).limit(10))).scalars().all()
            USERS[uid]={"profile":prof.profile_json if prof else {},"xp":prog.xp if prog else 0,
                        "words":prog.learned_words if prog else 0,"lessons":prog.completed_lessons if prog else 0,
                        "tests":prog.tests_done if prog else 0,
                        "history":[(m.role,m.message) for m in reversed(msgs)]}
    except Exception as e: logging.exception(e)

async def persist(uid,username=None,full_name=None,new_messages=None):
    if not Session or uid not in USERS: return
    u=USERS[uid]; prof=u.get("profile",{})
    try:
        async with Session() as s:
            stmt=pg_insert(DBUser).values(telegram_id=uid,username=username,full_name=full_name).on_conflict_do_update(
                index_elements=["telegram_id"],set_={"username":username or DBUser.username,"full_name":full_name or DBUser.full_name}).returning(DBUser.id)
            db_id=(await s.execute(stmt)).scalar_one()
            await s.execute(pg_insert(DBProfile).values(user_id=db_id,current_level=prof.get("level"),learning_goal=prof.get("goal"),profile_json=prof)
                .on_conflict_do_update(index_elements=["user_id"],set_={"current_level":prof.get("level"),"learning_goal":prof.get("goal"),"profile_json":prof}))
            await s.execute(pg_insert(DBProgress).values(user_id=db_id,xp=u["xp"],learned_words=u["words"],completed_lessons=u["lessons"],tests_done=u["tests"])
                .on_conflict_do_update(index_elements=["user_id"],set_={"xp":u["xp"],"learned_words":u["words"],"completed_lessons":u["lessons"],"tests_done":u["tests"]}))
            for role,text in (new_messages or []):
                s.add(DBMessage(user_id=db_id,role=role,message=text))
            await s.commit()
    except Exception as e: logging.exception(e)

async def delete_user_db(uid):
    if not Session: return
    try:
        async with Session() as s:
            u=(await s.execute(select(DBUser).where(DBUser.telegram_id==uid))).scalar_one_or_none()
            if u:
                for model in (DBProfile,DBProgress,DBMessage):
                    await s.execute(delete(model).where(model.user_id==u.id))
                await s.execute(delete(DBUser).where(DBUser.id==u.id)); await s.commit()
    except Exception as e: logging.exception(e)


QUESTIONS=[
 ("name","Isming nima?",None),
 ("age","Yoshing nechida?",["12-15","16-18","19-25","26-35","36+"]),
 ("level","Ingliz tili darajang qanday?",["Beginner","A1","A2","B1","B2","C1-C2","Bilmayman"]),
 ("goal","Nima maqsadda o'rganmoqchisan?",["Kundalik muloqot","IELTS","CEFR","Universitet","Ish va karyera","Sayohat","Erkin gapirish"]),
 ("skills","Qaysi ko'nikmani rivojlantirmoqchisan?",["Speaking","Listening","Reading","Writing","Grammar","Vocabulary","Barchasi"]),
 ("time","Kuniga qancha vaqt ajrata olasan?",["15 daqiqa","30 daqiqa","1 soat","1.5 soat","2 soat","3 soat+"]),
 ("deadline","Qachongacha maqsadingga erishmoqchisan?",["1 oy","3 oy","6 oy","1 yil","Aniq muddat yo'q"]),
 ("style","Qanday o'rganishni yoqtirasan?",["Test","Suhbat","Audio","Matn","O'yin","Aralash"]),
 ("language","Qaysi tilda tushuntirish berilsin?",["O'zbekcha","Ruscha","Inglizcha","Inglizcha + O'zbekcha"]),
 ("voice","Ovozli darslardan foydalanasanmi?",["Ha","Yo'q","Ikkalasi ham"]),
]

WORDS=[("achieve","erishmoq","I want to achieve my goal."),("improve","yaxshilamoq","I practice to improve my English."),("confident","ishonchli","She is confident when she speaks."),("opportunity","imkoniyat","This is a great opportunity."),("necessary","zarur","Practice is necessary every day."),("experience","tajriba","He has a lot of experience."),("decision","qaror","It was a difficult decision."),("environment","atrof-muhit","We must protect the environment."),("knowledge","bilim","Knowledge is power."),("available","mavjud","Are you available tomorrow?")]

GRAMMAR={"A1 Present Simple":"I/You/We/They + verb, He/She/It + verb+s\nMisollar: I work every day. She works every day.","A2 Past Simple":"Verb + ed (noto'g'ri fe'llar alohida)\nMisollar: I visited Tashkent. He went home.","B1 Present Perfect":"have/has + V3\nMisollar: I have lived here for 2 years.","B2 Conditionals":"If + Past Simple, would + verb\nMisollar: If I had money, I would travel."}

TESTS=[("She ___ to school every day.",["go","goes","going","gone"],1),("I have lived here ___ 2020.",["for","since","from","at"],1),("Choose synonym of 'happy':",["sad","glad","angry","tired"],1),("If I ___ rich, I would travel.",["am","was","were","be"],2),("He ___ his homework yesterday.",["do","does","did","done"],2)]

class S(StatesGroup):
    onboarding=State(); mentor=State(); writing=State(); test=State()

def menu():
    items=["🤖 AI Mentor","📚 Grammar Academy","🧠 Vocabulary Trainer","🎙️ Speaking Club","📝 Daily Test","✍️ Writing Assistant","🎓 IELTS Preparation","📊 My Progress","📅 My Learning Plan","⚙️ Settings"]
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=items[i]),KeyboardButton(text=items[i+1])] for i in range(0,len(items),2)],resize_keyboard=True)

def kb(options,prefix):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=o,callback_data=f"{prefix}:{i}")] for i,o in enumerate(options)])

async def ask(message_or_cb,state,idx):
    key,text,opts=QUESTIONS[idx]
    await state.update_data(idx=idx)
    msg=message_or_cb.message if isinstance(message_or_cb,CallbackQuery) else message_or_cb
    if opts: await msg.answer(f"{idx+1}/10. {text}",reply_markup=kb(opts,"onb"))
    else: await msg.answer(f"{idx+1}/10. {text}")

async def finish(msg,state,user_id):
    data=await state.get_data(); answers=data.get("answers",{})
    USERS[user_id]={"profile":answers,"xp":10,"history":[],"words":0,"lessons":0,"tests":0}
    await persist(user_id)
    await state.clear()
    await msg.answer(f"✅ Tayyor, {answers.get('name','')}!\n\nDaraja: {answers.get('level')}\nMaqsad: {answers.get('goal')}\nKuniga: {answers.get('time')}\n\nEndi menyudan tanla 👇",reply_markup=menu())

async def gemini(system,prompt,history=None):
    if not GEMINI_API_KEY: return "⚠️ GEMINI_API_KEY Renderda qo'shilmagan."
    contents=[]
    for role,text in (history or [])[-10:]:
        contents.append({"role":role,"parts":[{"text":text}]})
    contents.append({"role":"user","parts":[{"text":prompt}]})
    url=f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            r=await c.post(url,headers={"x-goog-api-key":GEMINI_API_KEY,"Content-Type":"application/json"},
                json={"systemInstruction":{"parts":[{"text":system}]},"contents":contents})
            r.raise_for_status(); d=r.json()
            return d["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as e:
        logging.exception(e); return "⚠️ AI hozir javob berolmadi. Birozdan keyin qayta urinib ko'r."

router=Router()

@router.message(CommandStart())
async def start(message:Message,state:FSMContext):
    await load_user(message.from_user.id)
    if message.from_user.id in USERS and USERS[message.from_user.id].get("profile"):
        await message.answer("Qaytganingdan xursandman! 👇",reply_markup=menu()); return
    await state.set_state(S.onboarding); await state.update_data(answers={},idx=0)
    await message.answer("Assalomu alaykum! 🎓 Men AI English Mentor-man.\nSenga individual reja tuzishim uchun 10 ta savol beraman.")
    await ask(message,state,0)

@router.message(Command("cancel"))
async def cancel(message:Message,state:FSMContext):
    await state.clear(); await message.answer("Bekor qilindi. Asosiy menyu 👇",reply_markup=menu())

@router.callback_query(S.onboarding,F.data.startswith("onb:"))
async def onb_cb(cb:CallbackQuery,state:FSMContext):
    data=await state.get_data(); idx=data["idx"]; answers=data.get("answers",{})
    key,_,opts=QUESTIONS[idx]; answers[key]=opts[int(cb.data.split(":")[1])]
    await state.update_data(answers=answers); await cb.answer()
    if idx+1<len(QUESTIONS): await ask(cb,state,idx+1)
    else: await finish(cb.message,state,cb.from_user.id)

@router.message(S.onboarding)
async def onb_text(message:Message,state:FSMContext):
    data=await state.get_data(); idx=data["idx"]; answers=data.get("answers",{})
    key,_,opts=QUESTIONS[idx]
    if opts: await message.answer("Tugmalardan birini tanla 👆"); return
    answers[key]=message.text.strip(); await state.update_data(answers=answers)
    if idx+1<len(QUESTIONS): await ask(message,state,idx+1)
    else: await finish(message,state,message.from_user.id)

def profile(uid): return USERS.get(uid,{}).get("profile",{})

@router.message(F.text=="🤖 AI Mentor")
async def mentor_start(message:Message,state:FSMContext):
    await state.set_state(S.mentor)
    await message.answer("🤖 AI Mentor rejimi yoqildi.\nInglizcha yoz, men xatolaringni tuzatib, suhbatni davom ettiraman.\nChiqish: /cancel")

@router.message(S.mentor)
async def mentor_chat(message:Message,state:FSMContext):
    u=USERS.setdefault(message.from_user.id,{"profile":{},"xp":0,"history":[],"words":0,"lessons":0,"tests":0})
    p=u["profile"]
    system=(f"Sen professional ingliz tili o'qituvchisisan. O'quvchi darajasi: {p.get('level','A2')}, maqsadi: {p.get('goal','muloqot')}. "
            "Inglizcha suhbatlash. Avval xatosi bo'lsa qisqa tuzat va o'zbekcha tushuntir, keyin suhbatni davom ettiruvchi savol ber. Javob qisqa bo'lsin.")
    await message.bot.send_chat_action(message.chat.id,"typing")
    ans=await gemini(system,message.text,u["history"])
    u["history"]+=[("user",message.text),("model",ans)]; u["xp"]+=2
    await persist(message.from_user.id,message.from_user.username,message.from_user.full_name,[("user",message.text),("model",ans)])
    await message.answer(ans)

@router.message(F.text=="✍️ Writing Assistant")
async def writing_start(message:Message,state:FSMContext):
    await state.set_state(S.writing); await message.answer("✍️ Inglizcha matningni yubor, tekshirib beraman. Chiqish: /cancel")

@router.message(S.writing)
async def writing_check(message:Message,state:FSMContext):
    await message.bot.send_chat_action(message.chat.id,"typing")
    ans=await gemini("Sen ingliz tili muharririsan. Matnni tekshir: 1) To'g'rilangan variant 2) Xatolar o'zbekcha tushuntirish bilan 3) Tabiiyroq variant. Qisqa va aniq yoz.",message.text)
    await message.answer(ans)

@router.message(F.text=="🧠 Vocabulary Trainer")
async def vocab(message:Message):
    w=random.sample(WORDS,5); u=USERS.get(message.from_user.id)
    if u: u["words"]+=5; u["xp"]+=5; await persist(message.from_user.id)
    text="🧠 Bugungi 5 ta so'z:\n\n"+"\n\n".join(f"**{a}** — {b}\n_{c}_" for a,b,c in w)
    await message.answer(text,parse_mode="Markdown")

@router.message(F.text=="📚 Grammar Academy")
async def grammar(message:Message):
    await message.answer("📚 Mavzuni tanla:",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=k,callback_data=f"gr:{i}")] for i,k in enumerate(GRAMMAR)]))

@router.callback_query(F.data.startswith("gr:"))
async def grammar_cb(cb:CallbackQuery):
    k=list(GRAMMAR)[int(cb.data.split(":")[1])]
    u=USERS.get(cb.from_user.id)
    if u: u["lessons"]+=1; u["xp"]+=10; await persist(cb.from_user.id)
    await cb.message.answer(f"📚 {k}\n\n{GRAMMAR[k]}"); await cb.answer()

@router.message(F.text=="📝 Daily Test")
async def test_start(message:Message,state:FSMContext):
    await state.set_state(S.test); await state.update_data(tidx=0,score=0)
    q,opts,_=TESTS[0]; await message.answer(f"📝 1/{len(TESTS)}\n\n{q}",reply_markup=kb(opts,"test"))

@router.callback_query(S.test,F.data.startswith("test:"))
async def test_cb(cb:CallbackQuery,state:FSMContext):
    data=await state.get_data(); idx=data["tidx"]; score=data["score"]
    if int(cb.data.split(":")[1])==TESTS[idx][2]: score+=1
    idx+=1; await cb.answer()
    if idx<len(TESTS):
        await state.update_data(tidx=idx,score=score); q,opts,_=TESTS[idx]
        await cb.message.answer(f"📝 {idx+1}/{len(TESTS)}\n\n{q}",reply_markup=kb(opts,"test"))
    else:
        await state.clear(); u=USERS.get(cb.from_user.id)
        if u: u["tests"]+=1; u["xp"]+=score*5; await persist(cb.from_user.id)
        await cb.message.answer(f"🏁 Natija: {score}/{len(TESTS)}",reply_markup=menu())

@router.message(F.text=="📅 My Learning Plan")
async def plan(message:Message):
    await load_user(message.from_user.id); p=profile(message.from_user.id); await message.bot.send_chat_action(message.chat.id,"typing")
    ans=await gemini("Sen o'quv rejasi tuzuvchi mutaxassissan. O'zbekcha, qisqa va aniq yoz.",
        f"Darajam {p.get('level','A2')}, maqsadim {p.get('goal','muloqot')}, kuniga {p.get('time','30 daqiqa')} o'qiyman, muddat {p.get('deadline','3 oy')}. Menga 1 haftalik kunlik reja tuz: har kuni Grammar, Vocabulary, Speaking vazifasi bilan.")
    await message.answer("📅 "+ans)

@router.message(F.text=="🎓 IELTS Preparation")
async def ielts(message:Message,state:FSMContext):
    await state.set_state(S.mentor)
    await message.answer("🎓 IELTS Speaking mashqi boshlaymiz. Men Part 1 savollarini beraman, inglizcha javob ber.\n\nFirst question: Where are you from?")

@router.message(F.text=="🎙️ Speaking Club")
async def speaking(message:Message):
    await message.answer("🎙️ Speaking Club tez orada ovozli bo'ladi.\nHozircha 🤖 AI Mentor da yozib mashq qil.")

@router.message(F.text=="📊 My Progress")
async def progress(message:Message):
    await load_user(message.from_user.id); u=USERS.get(message.from_user.id)
    if not u: await message.answer("Avval /start bos."); return
    p=u["profile"]
    await message.answer(f"📊 Progress\n\nDaraja: {p.get('level','-')}\nMaqsad: {p.get('goal','-')}\n⭐ XP: {u['xp']}\n🧠 So'zlar: {u['words']}\n📚 Darslar: {u['lessons']}\n📝 Testlar: {u['tests']}")

@router.message(F.text=="⚙️ Settings")
async def settings(message:Message):
    await message.answer("⚙️ Sozlamalar",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔄 Qaytadan boshlash",callback_data="reset")]]))

@router.callback_query(F.data=="reset")
async def reset(cb:CallbackQuery,state:FSMContext):
    USERS.pop(cb.from_user.id,None); await delete_user_db(cb.from_user.id); await state.clear(); await cb.answer()
    await cb.message.answer("O'chirildi. /start bosib qaytadan boshlang.")

@router.message()
async def fallback(message:Message):
    await message.answer("Menyudan tanla 👇 yoki /start bos.",reply_markup=menu())

bot=Bot(BOT_TOKEN); dp=Dispatcher(storage=MemoryStorage()); dp.include_router(router)

async def on_startup(app):
    await db_init()
    url=os.environ.get("RENDER_EXTERNAL_URL")
    if url:
        await bot.set_webhook(f"{url}/webhook",drop_pending_updates=True)
        logging.info(f"Webhook set: {url}/webhook")

async def health(request): return web.Response(text="AI English Mentor is running")

app=web.Application(); app.router.add_get("/",health); app.on_startup.append(on_startup)
SimpleRequestHandler(dispatcher=dp,bot=bot).register(app,path="/webhook")
setup_application(app,dp,bot=bot)

if __name__=="__main__":
    web.run_app(app,host="0.0.0.0",port=int(os.environ.get("PORT",10000)))
