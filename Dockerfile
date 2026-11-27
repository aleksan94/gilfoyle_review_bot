FROM python:3.12-slim
WORKDIR /app
COPY bot.py gitlab.py tracker.py .
CMD ["python", "-u", "bot.py"]
