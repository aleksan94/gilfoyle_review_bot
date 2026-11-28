FROM pragent/pr-agent:0.50.0@sha256:8978ae8f025883159ccc6f5bec51e6553347c77d14dbc5ca4bf3bb4a8726eb43
WORKDIR /bot
COPY bot.py gitlab.py tracker.py git_repository.py review.py agent_review.py agent_runner.py dialogue.py process_logs.py .
COPY prompts/ ./prompts/
ENTRYPOINT []
CMD ["python", "-u", "bot.py"]
