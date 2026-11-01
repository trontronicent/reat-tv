from app import winjob
from app.access import BehindGateway
from app.main import create_app
from config import load_settings

winjob.kill_children_on_exit()   # ffmpeg und Modell-Worker enden mit Reat TV, auch bei hartem Beenden
app = BehindGateway(create_app(load_settings()))
