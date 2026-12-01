"""本地开发入口：python run.py（容器内用 gunicorn）。"""
from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
