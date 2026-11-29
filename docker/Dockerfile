FROM pragent/pr-agent:0.50.0@sha256:8978ae8f025883159ccc6f5bec51e6553347c77d14dbc5ca4bf3bb4a8726eb43
WORKDIR /bot
COPY src/ ./src/
COPY prompts/ ./prompts/
COPY locales/ ./locales/
ENTRYPOINT []
CMD ["python", "-u", "src/bot.py"]
