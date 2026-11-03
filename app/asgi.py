from app import winjob
from app.access import BehindGateway
from app.main import create_app
from config import load_settings

winjob.kill_children_on_exit()   # ffmpeg and model worker end with Reat TV, even on a hard kill
app = BehindGateway(create_app(load_settings()))
