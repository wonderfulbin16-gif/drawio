FROM nginx:stable-alpine

COPY library/requirements.txt /opt/drawio-library/requirements.txt
RUN apk add --no-cache python3 py3-pip \
    && python3 -m venv /opt/drawio-library/venv \
    && /opt/drawio-library/venv/bin/pip install --no-cache-dir -r /opt/drawio-library/requirements.txt

COPY src/main/webapp/ /usr/share/nginx/html/
COPY LICENSE /usr/share/nginx/html/LICENSE
COPY library/backend.py library/start.sh /opt/drawio-library/
COPY library/index.html library/app.js library/styles.css /usr/share/nginx/html/library/
COPY library/nginx.conf /etc/nginx/conf.d/default.conf

RUN rm -rf /usr/share/nginx/html/WEB-INF /usr/share/nginx/html/META-INF \
    && printf '%s\n' "urlParams.offline = '1';" "urlParams.pwa = '0';" >> /usr/share/nginx/html/js/PreConfig.js \
    && nginx -t

EXPOSE 80
ENTRYPOINT ["/bin/sh", "/opt/drawio-library/start.sh"]
