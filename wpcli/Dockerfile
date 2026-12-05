FROM wordpress:cli

USER root

RUN apk add --no-cache mariadb-connector-c

COPY memory.ini /usr/local/etc/php/conf.d/zz-memory.ini

USER www-data
