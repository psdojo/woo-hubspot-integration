FROM wordpress:7.1.2-php8.3-apache

ARG WOOCOMMERCE_VERSION=11.2.1

# Install WP-CLI
RUN curl -fsSL \
    https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar \
    -o /usr/local/bin/wp \
    && chmod +x /usr/local/bin/wp

# Install WooCommerce into the WordPress image
RUN apt-get update \
    && apt-get install -y --no-install-recommends unzip default-mysql-client \
    && mkdir -p /usr/src/wordpress/wp-content/plugins \
    && curl -fsSL \
       "https://downloads.wordpress.org/plugin/woocommerce.${WOOCOMMERCE_VERSION}.zip" \
       -o /tmp/woocommerce.zip \
    && unzip /tmp/woocommerce.zip -d /usr/src/wordpress/wp-content/plugins/ \
    && rm -f /tmp/woocommerce.zip \
    && apt-get purge -y --auto-remove unzip \
    && rm -rf /var/lib/apt/lists/*

COPY mu-plugins/repro-test.php /usr/src/wordpress/wp-content/mu-plugins/repro-test.php
