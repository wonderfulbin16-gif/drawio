FROM nginx:stable-alpine

COPY src/main/webapp/ /usr/share/nginx/html/
COPY LICENSE /usr/share/nginx/html/LICENSE

RUN rm -rf /usr/share/nginx/html/WEB-INF /usr/share/nginx/html/META-INF     && printf '%s\n' "urlParams.offline = '1';" "urlParams.pwa = '0';"       >> /usr/share/nginx/html/js/PreConfig.js

EXPOSE 80
