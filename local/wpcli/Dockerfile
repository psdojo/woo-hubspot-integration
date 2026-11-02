FROM php:8.3-cli-trixie

ENV DEBIAN_FRONTEND=noninteractive
ENV WORDPRESS_CLI_VERSION=2.12.0
ENV WORDPRESS_CLI_SHA512=be928f6b8ca1e8dfb9d2f4b75a13aa4aee0896f8a9a0a1c45cd5d2c98605e6172e6d014dda2e27f88c98befc16c040cbb2bd1bfa121510ea5cdf5f6a30fe8832

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg \
      libcurl4-openssl-dev libicu-dev libonig-dev libxml2-dev libzip-dev; \
    docker-php-ext-install -j"$(nproc)" curl intl mbstring mysqli xml zip; \
    install -d /etc/apt/keyrings; \
curl -fsSL https://repo.mysql.com/RPM-GPG-KEY-mysql-2025 \
  | gpg --dearmor -o /etc/apt/keyrings/mysql.gpg; \
    echo "deb [signed-by=/etc/apt/keyrings/mysql.gpg] https://repo.mysql.com/apt/debian/ bookworm mysql-8.4-lts" \
      > /etc/apt/sources.list.d/mysql.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends mysql-community-client; \
    curl -fsSL \
      "https://github.com/wp-cli/wp-cli/releases/download/v${WORDPRESS_CLI_VERSION}/wp-cli-${WORDPRESS_CLI_VERSION}.phar" \
      -o /usr/local/bin/wp; \
    echo "${WORDPRESS_CLI_SHA512}  /usr/local/bin/wp" | sha512sum -c -; \
    chmod +x /usr/local/bin/wp; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /var/www/html
CMD ["wp", "shell"]
