import streamlit as st
import pandas as pd
import numpy as np
from supabase import create_client
from datetime import date
from streamlit.runtime.scriptrunner import RerunException, get_script_run_ctx

# ------------------------
# Config & Supabase Client
# ------------------------
st.set_page_config(page_title="NutriTracker (Admin+User)", page_icon="🍽", layout="wide")
SUPABASE_URL = st.secrets["supabase"]["url"]
SUPABASE_KEY = st.secrets["supabase"]["key"]
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

# ------------------------
# Load food dataset + from DB foods table
# ------------------------
@st.cache_data(ttl=600)
def load_food(path="Food_Nutrition.csv"):
    df = pd.read_csv(path)
    df.columns = df.columns.str.strip()
    df["name"] = df["name"].astype(str).str.lower().str.strip()
    for c in ["calories", "proteins", "fat", "carbohydrate"]:
        if c not in df.columns:
            df[c] = 0.0
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)

    # Load food from DB (user manual input)
    try:
        res = supabase.table("foods").select("*").execute()
        if not hasattr(res, "error") or not res.error:
            df_db = pd.DataFrame(res.data)
            if not df_db.empty:
                df_db["name"] = df_db["name"].astype(str).str.lower().str.strip()
                df_db = df_db[["name", "calories", "proteins", "fat", "carbohydrate"]]
                df = pd.concat([df, df_db], ignore_index=True)
                df = df.drop_duplicates(subset=["name"], keep="last")
    except Exception as e:
        print(f"Error fetch foods from db: {e}")
    return df

df_food = load_food()

# ------------------------
# Auth helpers
# ------------------------
def _parse_user(res):
    if res is None:
        return None
    if hasattr(res, "user") and res.user:
        return res.user
    if isinstance(res, dict) and res.get("user"):
        return res["user"]
    if hasattr(res, "data") and isinstance(res.data, dict) and res.data.get("user"):
        return res.data["user"]
    return None

def register_account(email, password):
    try:
        res = supabase.auth.sign_up({"email": email, "password": password})
        user = _parse_user(res)
        return user, res
    except Exception as e:
        return None, {"error": str(e)}

def login_account(email, password):
    try:
        res = supabase.auth.sign_in_with_password({"email": email, "password": password})
        user = _parse_user(res)
        return user, res
    except Exception as e:
        return None, {"error": str(e)}

def get_profile(user_id):
    try:
        res = supabase.table("profiles").select("*").eq("id", user_id).limit(1).execute()
        if not res.data or len(res.data) == 0:
            return None
        return res.data[0]
    except Exception as e:
        print(f"Error get_profile: {e}")
        return None

def is_admin_user(user_id):
    profile = get_profile(user_id)
    if profile and profile.get("is_admin") == True:
        return True
    return False

# ------------------------
# Nutrition calculations
# ------------------------
def calculate_bmr(age, weight_kg, height_m, gender):
    height_cm = height_m * 100
    if gender.upper() == "F":
        return 655 + (9.6 * weight_kg) + (1.8 * height_cm) - (4.7 * age)
    else:
        return 66 + (13.7 * weight_kg) + (5 * height_cm) - (6.8 * age)

def activity_factor(desc):
    mapping = {
        "Sedentary": 1.2,
        "Lightly active": 1.375,
        "Moderately active": 1.55,
        "Very active": 1.725,
        "Extra active": 1.9
    }
    return mapping.get(desc, 1.2)

def calculate_daily_calories(age, weight, height, gender, activity_desc, desired_weight, weeks):
    bmr = calculate_bmr(age, weight, height, gender)
    maintenance = bmr * activity_factor(activity_desc)
    calories_per_kg = 7700
    days = max(1, int(weeks * 7))
    daily_change = ((desired_weight - weight) * calories_per_kg) / days
    recommended = max(1200, maintenance + daily_change)
    return {"bmr": bmr, "maintenance": maintenance, "adjustment": daily_change, "recommended": recommended}

# ------------------------
# DB helpers for meals & foods
# ------------------------
def insert_meal_db(user_id, date_input, food_name, grams, calories, proteins, fat, carbohydrate):
    payload = {
        "user_id": user_id,
        "date": str(date_input),
        "food_name": food_name,
        "grams": float(grams),
        "calories": float(calories),
        "proteins": float(proteins),
        "fat": float(fat),
        "carbohydrate": float(carbohydrate)
    }
    res = supabase.table("meals").insert(payload).execute()
    if hasattr(res, "error") and res.error:
        return False, str(res.error)
    return True, "Berhasil menambahkan."

def get_meals_db(user_id=None, date_input=None):
    q = supabase.table("meals").select("*")
    if user_id:
        q = q.eq("user_id", user_id)
    if date_input:
        q = q.eq("date", str(date_input))
    res = q.execute()
    if hasattr(res, "error") and res.error:
        return pd.DataFrame()
    return pd.DataFrame(res.data)

def delete_meal_db(meal_id):
    res = supabase.table("meals").delete().eq("id", meal_id).execute()
    return res

def insert_food_db(name, calories, proteins, fat, carbohydrate):
    try:
        # Cek dulu apakah makanan sudah ada (case insensitive)
        res = supabase.table("foods").select("*").ilike("name", name).execute()
        if res.data and len(res.data) > 0:
            return False, "Makanan sudah ada di database."
        # Insert makanan baru
        payload = {
            "name": name.lower().strip(),
            "calories": float(calories),
            "proteins": float(proteins),
            "fat": float(fat),
            "carbohydrate": float(carbohydrate),
        }
        res_insert = supabase.table("foods").insert(payload).execute()
        if hasattr(res_insert, "error") and res_insert.error:
            return False, f"Error simpan makanan: {res_insert.error}"
        return True, "Makanan berhasil disimpan ke database."
    except Exception as e:
        return False, f"Error insert food db: {str(e)}"

# ------------------------
# Recommendation logic
# ------------------------
def recommend_for_target(target_cal, n_recs=5, max_fat_per_100g=15):
    df = df_food.copy()
    df = df[df["fat"] <= max_fat_per_100g]
    df["cal_diff"] = (df["calories"] - target_cal).abs()
    df["protein_rank"] = df["proteins"]
    df = df.sort_values(by=["protein_rank", "cal_diff"], ascending=[False, True])
    recs = df.head(n_recs).copy()
    recs["suggested_grams"] = recs.apply(
        lambda r: int(np.clip(round(target_cal * 100.0 / (r["calories"] + 1e-6)), 10, 2000)), axis=1
    )
    recs = recs[["name", "calories", "proteins", "fat", "carbohydrate", "suggested_grams"]]
    recs = recs.reset_index(drop=True)
    return recs

# ------------------------
# Session state init
# ------------------------
if "page" not in st.session_state:
    st.session_state.page = "welcome"
if "user" not in st.session_state:
    st.session_state.user = None
if "daily_cal" not in st.session_state:
    st.session_state.daily_cal = None
if "profile" not in st.session_state:
    st.session_state.profile = {}
if "custom_meal_name" not in st.session_state:
    st.session_state.custom_meal_name = ""
if "custom_meal_grams" not in st.session_state:
    st.session_state.custom_meal_grams = 100

# ------------------------
# Navigation helper
# ------------------------
def nav_to(page_name):
    st.session_state.page = page_name
    raise RerunException(get_script_run_ctx())

# ------------------------
# Activity descriptions for UI
# ------------------------
activity_options = {
    "Sedentary": "Aktivitas sangat sedikit, kebanyakan duduk",
    "Lightly active": "Aktivitas ringan, seperti jalan santai",
    "Moderately active": "Aktivitas sedang, olahraga ringan 3-5 kali/minggu",
    "Very active": "Aktivitas berat, olahraga intens 6-7 kali/minggu",
    "Extra active": "Aktivitas sangat berat, kerja fisik berat atau atlet profesional"
}

# ------------------------
# UI pages
# ------------------------

# Admin login tombol kecil pojok kanan atas
def admin_login_button():
    if st.session_state.user is None:
        if st.button("Login Admin", key="btn_login_admin"):
            nav_to("login_admin")

def page_welcome():
    admin_login_button()
    st.title("🍽 NutriTracker — Selamat datang")
    st.markdown("Pilih tindakan:")
    col1, col2 = st.columns(2)
    with col1:
        if st.button("🔐 Login"):
            nav_to("login")
    with col2:
        if st.button("🆕 Register"):
            nav_to("register")


def page_register():
    admin_login_button()  # Tampilkan tombol kecil login admin di pojok kanan atas

    st.header("🆕 Register")
    with st.form("register_form"):
        email = st.text_input("Email")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Daftar")

    if submitted:
        user, raw = register_account(email, password)
        if user:
            st.success("Registrasi selesai. Silakan cek email verifikasi jika diperlukan, lalu login.")
            try:
                # Pastikan id user valid sebelum upsert ke profil
                if user.id:
                    supabase.table("profiles").upsert({"id": user.id, "email": email, "is_admin": False}).execute()
            except Exception as e:
                st.warning(f"Warning saat menyimpan profil: {e}")

            if st.button("Kembali ke Welcome"):
                nav_to("welcome")
        else:
            st.error(f"Gagal registrasi: {raw}")

    if st.button("Kembali"):
        nav_to("welcome")

def page_login():
    admin_login_button()
    st.header("🔐 Login User")
    with st.form("login_form"):
        email = st.text_input("Email", key="login_email")
        password = st.text_input("Password", type="password", key="login_pass")
        submitted = st.form_submit_button("Masuk")
    if submitted:
        user, raw = login_account(email, password)
        if user:
            st.success("Login berhasil.")
            st.session_state.user = user
            profile = get_profile(user.id)
            st.session_state.profile = profile or {}
            if is_admin_user(user.id):
                nav_to("admin")
            else:
                nav_to("dashboard")
        else:
            st.error("Login gagal. Periksa email/password.")

    if st.button("Kembali"):
        nav_to("welcome")

def page_login_admin():
    st.header("🔐 Login Admin")
    with st.form("login_admin_form"):
        email = st.text_input("Email admin", key="login_admin_email")
        password = st.text_input("Password admin", type="password", key="login_admin_pass")
        submitted = st.form_submit_button("Masuk Admin")
    if submitted:
        user, raw = login_account(email, password)
        if user and is_admin_user(user.id):
            st.success("Login admin berhasil.")
            st.session_state.user = user
            st.session_state.profile = get_profile(user.id) or {}
            nav_to("admin")
        else:
            st.error("Login gagal. Pastikan akun admin benar.")

    if st.button("Kembali"):
        nav_to("welcome")

def page_dashboard():
    if not st.session_state.user:
        st.error("Silakan login terlebih dahulu.")
        nav_to("welcome")
    else:
        st.sidebar.title("Menu")
        if st.sidebar.button("Dashboard"):
            nav_to("dashboard")
        if st.sidebar.button("Rekomendasi & Kalkulator"):
            nav_to("recommend")
        if st.sidebar.button("Catatan Makanan"):
            nav_to("my_meals")
        if is_admin_user(st.session_state.user.id):
            if st.sidebar.button("Admin Panel"):
                nav_to("admin")
        if st.sidebar.button("Logout"):
            st.session_state.user = None
            st.session_state.profile = {}
            st.session_state.daily_cal = None
            nav_to("welcome")

        st.header(f"👋 Halo, {st.session_state.user.email}")
        st.write("Gunakan menu di sidebar untuk navigasi.")

def page_recommend():
    if not st.session_state.user:
        st.error("Silakan login terlebih dahulu.")
        nav_to("welcome")

    st.header("🎯 Kalkulator Kebutuhan Kalori & Rekomendasi Makanan")

    with st.expander("Isi data untuk menghitung kebutuhan kalori harian"):
        col1, col2 = st.columns(2)
        with col1:
            age = st.number_input("Usia (tahun)", min_value=10, value=25)
            gender = st.selectbox("Jenis kelamin", ["M", "F"])
            weight = st.number_input("Berat sekarang (kg)", min_value=20.0, value=65.0)
            desired_weight = st.number_input("Berat target (kg)", min_value=20.0, value=weight)
        with col2:
            height = st.number_input("Tinggi (m)", min_value=1.0, value=1.70, step=0.01)
            col_act, col_desc = st.columns([2,4])
            with col_act:
                activity = st.selectbox("Aktivitas harian", list(activity_options.keys()))
            with col_desc:
                st.markdown(f"**Deskripsi:** {activity_options[activity]}")
            target_weeks = st.number_input("Waktu capai target (minggu)", min_value=1, value=8)
        if st.button("Hitung kebutuhan kalori"):
            cal = calculate_daily_calories(age, weight, height, gender, activity, desired_weight, target_weeks)
            st.session_state.daily_cal = cal["recommended"]
            st.success(f"Rekomendasi kalori harian: {st.session_state.daily_cal:.0f} kcal")
            st.write(f"- BMR: {cal['bmr']:.1f} kcal")
            st.write(f"- Maintenance: {cal['maintenance']:.1f} kcal")
            st.write(f"- Adjustment per hari (target): {cal['adjustment']:.1f} kcal")

    if st.session_state.daily_cal:
        st.subheader("Pilih opsi rekomendasi makanan")
        option = st.radio("Pilih tipe rekomendasi", ["Rekomendasi Otomatis", "Input Makanan Sendiri"])
        if option == "Rekomendasi Otomatis":
            n = st.slider("Jumlah rekomendasi per meal", 1, 10, 3)
            max_fat = st.slider("Batasi lemak maksimal per 100g (gram)", 0, 60, 15)
            st.write("Pembagian target: Sarapan 30%, Makan Siang 40%, Makan Malam 30%")
            meal_ratios = {"Sarapan": 0.3, "Makan Siang": 0.4, "Makan Malam": 0.3}
            for meal, ratio in meal_ratios.items():
                target = st.session_state.daily_cal * ratio
                st.markdown(f"### {meal} — target ≈ **{target:.0f} kcal**")
                recs = recommend_for_target(target, n_recs=n, max_fat_per_100g=max_fat)
                for i, row in recs.iterrows():
                    cols = st.columns([3,1,1,1])
                    with cols[0]:
                        st.write(f"**{row['name'].title()}** — {row['calories']:.0f} kcal/100g — Protein {row['proteins']:.1f}g — Fat {row['fat']:.1f}g")
                    with cols[1]:
                        g = st.number_input(f"Gram untuk pilih ({meal}-{i})", min_value=10, max_value=2000, value=int(row["suggested_grams"]), key=f"g_{meal}_{i}")
                    with cols[2]:
                        if st.button(f"Tambah ke {meal}", key=f"add_{meal}_{i}"):
                            factor = g / 100
                            ok, msg = insert_meal_db(
                                st.session_state.user.id, date.today(), row["name"], g,
                                row["calories"]*factor, row["proteins"]*factor,
                                row["fat"]*factor, row["carbohydrate"]*factor
                            )
                            if ok:
                                st.success(f"Ditambahkan: {row['name'].title()} ({g} g)")
                            else:
                                st.error(msg)
                    with cols[3]:
                        st.write("")
        else:
            st.subheader("Input Makanan Sendiri ke Catatan")
            food_name = st.text_input("Nama makanan (gunakan nama yang ada di database untuk nutrisi akurat)", key="custom_food_name")
            grams = st.number_input("Berat (gram)", min_value=10, max_value=2000, value=100, key="custom_food_grams")
            calories = st.number_input("Kalori per 100g", min_value=0.0, value=0.0, step=0.1, key="custom_calories")
            proteins = st.number_input("Protein per 100g (gram)", min_value=0.0, value=0.0, step=0.1, key="custom_proteins")
            fat = st.number_input("Lemak per 100g (gram)", min_value=0.0, value=0.0, step=0.1, key="custom_fat")
            carbohydrate = st.number_input("Karbohidrat per 100g (gram)", min_value=0.0, value=0.0, step=0.1, key="custom_carb")
            if st.button("Tambah ke catatan makanan manual"):
                food_name_final = food_name.strip().lower()
                if food_name_final == "":
                    st.error("Nama makanan harus diisi.")
                elif calories == 0 and proteins == 0 and fat == 0 and carbohydrate == 0:
                    st.error("Isi setidaknya satu nilai nutrisi.")
                else:
                    factor = grams / 100
                    # Insert ke catatan meals
                    ok_meal, msg_meal = insert_meal_db(st.session_state.user.id, date.today(), food_name_final, grams,
                                                      calories*factor, proteins*factor, fat*factor, carbohydrate*factor)
                    if ok_meal:
                        # Insert ke foods db (jika belum ada)
                        ok_food, msg_food = insert_food_db(food_name_final, calories, proteins, fat, carbohydrate)
                        if ok_food:
                            st.success("Berhasil menambahkan makanan dan menyimpan data makanan baru.")
                        else:
                            st.info(msg_food)
                        # Reset input
                        st.session_state.custom_food_name = ""
                        st.session_state.custom_food_grams = 100
                        st.session_state.custom_calories = 0.0
                        st.session_state.custom_proteins = 0.0
                        st.session_state.custom_fat = 0.0
                        st.session_state.custom_carb = 0.0
                    else:
                        st.error(f"Gagal menambahkan ke catatan: {msg_meal}")

def page_my_meals():
    if not st.session_state.user:
        st.error("Silakan login terlebih dahulu.")
        nav_to("welcome")

    st.header("📒 Catatan Makanan Hari Ini")
    meals_df = get_meals_db(user_id=st.session_state.user.id, date_input=date.today())
    if meals_df.empty:
        st.info("Belum ada catatan makanan hari ini.")
        return

    meals_df["total_cal"] = meals_df["calories"]
    meals_df["total_protein"] = meals_df["proteins"]
    meals_df["total_fat"] = meals_df["fat"]
    meals_df["total_carb"] = meals_df["carbohydrate"]

    total_calories = meals_df["total_cal"].sum()
    total_protein = meals_df["total_protein"].sum()
    total_fat = meals_df["total_fat"].sum()
    total_carb = meals_df["total_carb"].sum()

    for idx, row in meals_df.iterrows():
        cols = st.columns([5,1,1,1,1])
        with cols[0]:
            st.write(f"**{row['food_name'].title()}** — {row['grams']} g")
        with cols[1]:
            st.write(f"{row['calories']:.1f} kcal")
        with cols[2]:
            st.write(f"{row['proteins']:.1f} g")
        with cols[3]:
            st.write(f"{row['fat']:.1f} g")
        with cols[4]:
            if st.button("Hapus", key=f"del_{row['id']}"):
                delete_meal_db(row["id"])
                st.experimental_rerun()

    st.markdown("---")
    st.write(f"**Total Kalori:** {total_calories:.1f} kcal")
    st.write(f"**Total Protein:** {total_protein:.1f} g")
    st.write(f"**Total Lemak:** {total_fat:.1f} g")
    st.write(f"**Total Karbohidrat:** {total_carb:.1f} g")

def page_admin():
    if not st.session_state.user or not is_admin_user(st.session_state.user.id):
        st.error("Hanya admin yang dapat mengakses halaman ini.")
        nav_to("welcome")

    st.title("🛠 Admin Panel")
    st.write("Ini adalah halaman admin.")
    st.write("User:", st.session_state.user.email)

    if st.button("Logout Admin"):
        st.session_state.user = None
        st.session_state.profile = {}
        nav_to("welcome")

# ------------------------
# Main app routing
# ------------------------

def main():
    page = st.session_state.page

    if page == "welcome":
        page_welcome()
    elif page == "login":
        page_login()
    elif page == "register":
        page_register()
    elif page == "dashboard":
        page_dashboard()
    elif page == "recommend":
        page_recommend()
    elif page == "my_meals":
        page_my_meals()
    elif page == "admin":
        page_admin()
    elif page == "login_admin":
        page_login_admin()
    else:
        st.write("Halaman tidak ditemukan.")
        if st.button("Kembali ke awal"):
            nav_to("welcome")

if __name__ == "__main__":
    main()
