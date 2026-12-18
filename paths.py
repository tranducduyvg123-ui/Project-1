"""Đường dẫn và môi trường chạy: khác nhau giữa chạy từ mã nguồn và bản đóng gói (.exe)."""
import logging, os, sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

APP_NAME = 'VideoDubTool'
FROZEN = bool(getattr(sys, 'frozen', False))
BASE = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent.parent))  # nơi chứa static, bin


def _data_dir():
    if os.environ.get('VDT_DATA'):
        return Path(os.environ['VDT_DATA'])
    if sys.platform == 'win32':
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / APP_NAME
    return Path.home() / '.local' / 'share' / APP_NAME


DATA_DIR = _data_dir()
JOBS_DIR = DATA_DIR / 'jobs'
DATA_DIR.mkdir(parents=True, exist_ok=True)
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# Mô hình Whisper tải về nằm cạnh dữ liệu của app, không rải khắp ổ đĩa.
os.environ.setdefault('HF_HOME', str(DATA_DIR / 'models'))

# ffmpeg đi kèm bản cài đặt.
_bin = BASE / 'bin'
if _bin.is_dir():
    os.environ['PATH'] = str(_bin) + os.pathsep + os.environ.get('PATH', '')


def documents_dir():
    if sys.platform == 'win32':
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(0, 5, 0, 0, buf) == 0:  # 5 = thư mục Documents
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / 'Documents'


def setup_logging():
    """Bản .exe không có cửa sổ lệnh, nên ghi nhật ký ra file để tìm lỗi."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w')
    if sys.stderr is None:
        sys.stderr = open(os.devnull, 'w')
    h = RotatingFileHandler(DATA_DIR / 'app.log', maxBytes=1_000_000, backupCount=2, encoding='utf-8')
    h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(h)
