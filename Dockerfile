FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY bot.py gitlab.py tracker.py git_repository.py review.py .
CMD ["python", "-u", "bot.py"]
