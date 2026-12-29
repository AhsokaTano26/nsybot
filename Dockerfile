FROM python:3.12 as requirements_stage

WORKDIR /wheel

RUN python -m pip install --user pipx

COPY ./pyproject.toml \
  ./requirements.txt \
  /wheel/


RUN python -m pip wheel --wheel-dir=/wheel --no-cache-dir --requirement ./requirements.txt

RUN python -m pipx run --no-cache nb-cli generate -f /tmp/bot.py


FROM python:3.12-slim

WORKDIR /app

ENV TZ Asia/Shanghai
ENV PYTHONPATH=/app

# RSS 正文卡片在本地渲染，运行时无需另行下载字体。
RUN apt-get update \
  && apt-get install -y --no-install-recommends fonts-noto-cjk fonts-noto-color-emoji libfribidi0 \
  && rm -rf /var/lib/apt/lists/*

COPY ./docker/gunicorn_conf.py ./docker/start.sh ./docker/prestart.sh /app/
RUN chmod +x /app/start.sh /app/prestart.sh

ENV APP_MODULE _main:app
ENV MAX_WORKERS 1
ENV WEB_CONCURRENCY 1

COPY --from=requirements_stage /tmp/bot.py /app
COPY ./docker/_main.py /app
COPY --from=requirements_stage /wheel /wheel

RUN pip install --no-cache-dir gunicorn uvicorn[standard] nonebot2 nb-cli \
  && pip install --no-cache-dir --no-index --force-reinstall --find-links=/wheel -r /wheel/requirements.txt && rm -rf /wheel

# 让 glibc 及时归还卡片渲染、图片上传后空闲的大块堆内存。
ENV MALLOC_TRIM_THRESHOLD_=131072
COPY . /app/

CMD ["/app/start.sh"]
