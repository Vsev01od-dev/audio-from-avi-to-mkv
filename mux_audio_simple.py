import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional, Tuple

# ====================== НАСТРОЙКИ ПОЛЬЗОВАТЕЛЯ ======================
# Скрипт переносит русскую звуковую дорожку из видео А (AVI) в видео Б (MKV)
# Сопоставление файлов делается по номеру эпизода в имени (шаблон ...E01..., ...E123...).

SRC_A_DIR = Path(r"")     # путь к видео (А) AVI (A_E01.avi ...)
SRC_B_DIR = Path(r"")       # путь к видео (Б) MKV (UP_E01.mkv ...)
OUT_DIR   = Path(r"")       # Куда писать выходное видео

INPLACE_REPLACE = False  # True → заменить озвучку MKV "на месте", без создания нового файла

# Из имени файла добываем эпизод по шаблону E\d{2,3} → '01', '123'
EP_REGEX = re.compile(r'E(\d{2,3})', re.IGNORECASE)

# Какую аудиодорожку выдирать из AVI и какими метаданными пометить её в MKV
AUDIO_INDEX = 0 # индекс дорожки из AVI (0 — первая)
RUS_TITLE   = "Russian (Ancord)"
RUS_LANG    = "rus" # трёхбуквенный код языка для MKV

# Включить/выключить сдвиг русской дорожки и значение сдвига
ENABLE_AUDIO_SHIFT   = False   # True → применить сдвиг
AUDIO_SHIFT_SECONDS  = -4.0     # например, -4.0 = влево на 4 секунды; +2.5 = вправо на 2.5 сек

TOLERANCE_SEC = 1.0        # допустимая разница длительностей A/B, выше — предупреждение

# Если True — пробуем поставить default через mkvpropedit (лучший способ для ТВ)
USE_MKVPROPEDIT = True





# Универсальный запуск внешней команды (ffmpeg, ffprobe, mkvpropedit).
# Печатает выполняемую команду, возвращает CompletedProcess,
# и при необходимости поднимает исключение, если код возврата != 0.
def run(cmd, check=True):
    print(">>", " ".join(shlex.quote(c) for c in cmd))
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode != 0:
        print("STDOUT:\n", p.stdout)
        print("STDERR:\n", p.stderr, file=sys.stderr)
        if check:
            raise subprocess.CalledProcessError(p.returncode, cmd, p.stdout, p.stderr)
    return p


# Проверяем наличие ffprobe/ffmpeg в PATH. Возвращаем имена бинарей.
def ensure_fftools() -> Tuple[str, str]:
    try:
        run(["ffprobe", "-version"])
        run(["ffmpeg", "-version"])
    except Exception:
        print("Ошибка: не найден ffmpeg/ffprobe в PATH. Установите FFmpeg и добавьте в PATH.", file=sys.stderr)
        raise
    return "ffprobe", "ffmpeg"


# Проверяем, доступен ли mkvpropedit (для выставления флага default без перекодирования).
def have_mkvpropedit() -> bool:
    try:
        run(["mkvpropedit", "--version"], check=False)
        return True
    except Exception:
        return False


# Читает длительность файла через ffprobe. Возвращает секунды (float) либо None.
def ffprobe_duration(ffprobe: str, p: Path) -> Optional[float]:
    try:
        proc = run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(p)])
        return float(proc.stdout.strip())
    except Exception:
        return None


# Достаёт номер эпизода из имени файла по EP_REGEX. Например, '...E01...' → '01'.
def extract_episode_id(name: str) -> Optional[str]:
    m = EP_REGEX.search(name)
    return m.group(1) if m else None


# Строит индекс {эпизод → Path} по содержимому папки.
# Берёт первый подходящий файл на эпизод (если их несколько — последний перезапишет).
def index_by_episode(folder: Path) -> Dict[str, Path]:
    out: Dict[str, Path] = {}
    for f in folder.iterdir():
        if f.is_file():
            eid = extract_episode_id(f.name)
            if eid:
                out[eid] = f
    return out

# Создаёт уникальное временное имя файла в указанной папке с заданным суффиксом.
def mkstemp_in_folder(folder: Path, suffix: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    i = 0
    while True:
        p = folder / f"__tmp_{i}{suffix}"
        if not p.exists():
            return p
        i += 1


# Извлекает указанную аудиодорожку из AVI «как есть» (copy) в отдельный контейнер (mka/…).
def extract_audio(ffmpeg: str, src_avi: Path, out_audio: Path, audio_index: int) -> None:
    out_audio.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg, "-y", "-i", str(src_avi), "-map", f"0:a:{audio_index}", "-c:a", "copy", str(out_audio)]
    run(cmd)
    if not out_audio.exists() or out_audio.stat().st_size == 0:
        raise RuntimeError(f"Извлечение аудио не дало файла: {out_audio}")

"""
Делает новый MKV, где:
      1) Видео — из исходного MKV (копированием, без перекодирования).
      2) Первая аудиодорожка — русская (извлечённая), опционально со сдвигом.
      3) Следом — все исходные аудиодорожки.
    Проставляет language/title для русской дорожки. Всё — без перекодирования (copy).
"""
def mux_with_ru_first(ffmpeg: str, src_mkv: Path, ru_audio: Path, out_mkv: Path) -> None:
    out_mkv.parent.mkdir(parents=True, exist_ok=True)

    # База: сначала вход #0 — видео (исходный MKV)
    cmd = [ffmpeg, "-y", "-i", str(src_mkv)]

    # Если нужно — сдвинем русскую аудиодорожку ПЕРЕД тем, как подать её как вход #1
    # -itsoffset влияет на СЛЕДУЮЩИЙ -i
    if ENABLE_AUDIO_SHIFT and abs(AUDIO_SHIFT_SECONDS) > 1e-9:
        cmd += ["-itsoffset", str(AUDIO_SHIFT_SECONDS)]

    # Теперь вход #1 — русская дорожка (после -itsoffset при необходимости)
    cmd += ["-i", str(ru_audio)]

    # Порядок маппинга: видео → RU-аудио → все старые аудио
    cmd += [
        "-map", "0:v",  # все видео-дорожки из исходника (как правило 1)
        "-map", "1:a:0",   # русская дорожка (теперь она пойдёт как s:a:0)
        "-map", "0:a?",    # все исходные аудио (если есть)
        "-c", "copy",
        # Метаданные для НОВОЙ (первой) аудиодорожки → s:a:0 (после ремукса это будет именно она)
        "-metadata:s:a:0", f"language={RUS_LANG}",
        "-metadata:s:a:0", f"title={RUS_TITLE}",
        str(out_mkv),
    ]

    run(cmd)

# Ставит дефолтной ПЕРВУЮ аудиодорожку (a1), а остальным снимает default.
# Сначала снимем default со всех (a1..a8 на всякий случай), потом выставим a1.
def set_default_audio_mkvpropedit(mkv_path: Path) -> None:
    edits = []
    for i in range(1, 9): # на всякий случай обнулим первые 8 дорожек
        edits += ["--edit", f"track:a{i}", "--set", "flag-default=0"]
    edits += ["--edit", "track:a1", "--set", "flag-default=1"]

    cmd = ["mkvpropedit", str(mkv_path)] + edits
    run(cmd, check=True)


# Фолбэк, если нет mkvpropedit: второй проход через ffmpeg, чтобы проставить disposition.
# Проставляем default для a:0, снимаем default у остальных (по оценке числа дорожек).
def set_default_audio_ffmpeg(ffmpeg: str, in_mkv: Path, out_mkv: Path, audio_tracks_count_guess: int = 3) -> None:
    args = [
        ffmpeg, "-y",
        "-i", str(in_mkv),
        "-map", "0",
        "-c", "copy",
        "-disposition:a:0", "default",
    ]
    for i in range(1, max(3, audio_tracks_count_guess)):
        args += [f"-disposition:a:{i}", "0"]
    args.append(str(out_mkv))
    run(args)

def main():
    # Проверяем инструменты
    ffprobe, ffmpeg = ensure_fftools()
    have_mkvpe = USE_MKVPROPEDIT and have_mkvpropedit()

    # Проверяем входные папки
    if not SRC_A_DIR.exists() or not SRC_B_DIR.exists():
        print("Проверьте пути SRC_A_DIR / SRC_B_DIR.", file=sys.stderr)
        sys.exit(1)

    # Индексы эпизодов по папкам
    a_idx = index_by_episode(SRC_A_DIR)
    b_idx = index_by_episode(SRC_B_DIR)

    # Находим пересечение эпизодов (только те, что есть и там, и там)
    common_eps = sorted(set(a_idx.keys()) & set(b_idx.keys()), key=lambda x: (len(x), x))
    if not common_eps:
        print("Не найдено совпадающих эпизодов. Проверь EP_REGEX и имена файлов.", file=sys.stderr)
        sys.exit(2)

    # Папка вывода (если не «на месте»)
    if not INPLACE_REPLACE:
        OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"Найдено общих эпизодов: {len(common_eps)}")

    # Обрабатываем по каждому эпизоду
    for eid in common_eps:
        avi = a_idx[eid] # исходное аудио
        mkv = b_idx[eid] # приёмник

        # Сверим длительности для грубой оценки синхры
        dur_a = ffprobe_duration(ffprobe, avi)
        dur_b = ffprobe_duration(ffprobe, mkv)
        if dur_a and dur_b:
            diff = abs(dur_a - dur_b)
            print(f"[E{eid}] длительности: A={dur_a:.3f}s B={dur_b:.3f}s |Δ|={diff:.3f}s")
            if diff > TOLERANCE_SEC:
                print(f"⚠️ [E{eid}] Предупреждение: разница длительностей > {TOLERANCE_SEC}s. Возможен рассинхрон.", file=sys.stderr)

        # Временный файл для извлечённого аудио (рядом с исходником или в OUT_DIR)
        tmp_audio = mkstemp_in_folder(OUT_DIR if not INPLACE_REPLACE else mkv.parent, suffix=f".E{eid}.mka")

        try:
            # 1) Извлекаем аудио из AVI
            extract_audio(ffmpeg, avi, tmp_audio, AUDIO_INDEX)

            if INPLACE_REPLACE:
                # 2) Ремукс в tmp рядом с исходником: русская первая
                tmp_out = mkv.with_suffix(".tmp.mkv")
                mux_with_ru_first(ffmpeg, mkv, tmp_audio, tmp_out)

                # 3) Сделать русскую дефолтной
                if have_mkvpe:
                    set_default_audio_mkvpropedit(tmp_out)
                    final_path = mkv
                    tmp_out.replace(final_path)
                else:
                    # фолбэк через ffmpeg (второй проход)
                    tmp_out2 = mkv.with_suffix(".tmp2.mkv")
                    set_default_audio_ffmpeg(ffmpeg, tmp_out, tmp_out2)
                    tmp_out.unlink(missing_ok=True)
                    tmp_out2.replace(mkv)

                print(f"[E{eid}] Заменён на месте: {mkv.name}")
            else:
                # 2) Ремукс в OUT_DIR: имя E01.mkv
                out_path = OUT_DIR / f"E{eid}.mkv"
                mux_with_ru_first(ffmpeg, mkv, tmp_audio, out_path)

                # 3) Сделать русскую дефолтной
                if have_mkvpe:
                    set_default_audio_mkvpropedit(out_path)
                else:
                    out_path2 = OUT_DIR / f"E{eid}.def.mkv"
                    set_default_audio_ffmpeg(ffmpeg, out_path, out_path2)
                    out_path.unlink(missing_ok=True)
                    out_path2.replace(out_path)

                print(f"[E{eid}] Создан файл: {out_path.name}")

        finally:
            # Убираем временный аудиофайл
            try:
                tmp_audio.unlink(missing_ok=True)
            except Exception:
                pass

    print("\nГотово.")

if __name__ == "__main__":
    # Точка входа: запускаем пайплайн
    main()


