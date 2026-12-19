FROM python:3.13-slim-trixie
LABEL maintenance="admin@elinordata.org"

ENV DEBIAN_FRONTEND noninteractive
ENV LANG C.UTF-8
ENV LANGUAGE C.UTF-8
ENV LC_ALL C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    gnupg \
    wget \
    && wget --quiet -O - https://www.postgresql.org/media/keys/ACCC4CF8.asc \
       | gpg --dearmor -o /usr/share/keyrings/pgdg.gpg \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] http://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update

RUN apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    less \
    nano \
    supervisor \
    nginx \
    postgresql-client-18 \
    gdal-bin

RUN pip install --upgrade pip
ADD ./requirements.txt requirements.txt
RUN pip install --upgrade -r requirements.txt
RUN rm requirements.txt

RUN groupadd webapps
RUN useradd webapp -G webapps
RUN mkdir -p /var/log/webapp/ && chown -R webapp /var/log/webapp/ && chmod -R u+rX /var/log/webapp/
RUN mkdir -p /var/run/webapp/ && chown -R webapp /var/run/webapp/ && chmod -R u+rX /var/run/webapp/
RUN mkdir -p /tmp/webapp/
RUN touch /tmp/webapp/std_out_backup.log
RUN chown -R webapp:webapps /tmp/webapp/ && chmod -R u+rX /tmp/webapp/
ADD ./config/gunicorn.conf /

RUN rm /etc/nginx/sites-enabled/default && rm /etc/nginx/sites-available/default
ADD ./config/webapp.nginxconf /etc/nginx/sites-enabled/

RUN mkdir -p /var/log/supervisor
ADD ./config/supervisor_conf.d/*.conf /etc/supervisor/conf.d/

WORKDIR /var/projects/webapp
ADD ./src .

EXPOSE 80 8000 443
CMD ["supervisord", "-n", "-c", "/etc/supervisor/supervisord.conf"]
