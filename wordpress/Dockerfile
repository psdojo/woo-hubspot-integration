FROM wordpress:7.1.2-php8.3-apache

ARG WOOCOMMERCE_VERSION=11.2.1


# Install WooCommerce into the WordPress image
RUN apt-get update \
    && apt-get install -y --no-install-recommends unzip \
    && mkdir -p /usr/src/wordpress/wp-content/plugins \
    && curl -fsSL \
       "https://downloads.wordpress.org/plugin/woocommerce.${WOOCOMMERCE_VERSION}.zip" \
       -o /tmp/woocommerce.zip \
    && unzip /tmp/woocommerce.zip -d /usr/src/wordpress/wp-content/plugins/ \
    && rm -f /tmp/woocommerce.zip \
    && apt-get purge -y --auto-remove unzip \
    && rm -rf /var/lib/apt/lists/*

COPY memory.ini /usr/local/etc/php/conf.d/zz-memory.ini

# mu-plugins comes from the ./wordpress/mu-plugins bind mount (compose.yml).
# Do NOT copy it into /usr/src/wordpress: that creates wp-content/mu-plugins in the
# image, and the entrypoint's `tar --owner www-data` then chowns the host mountpoint.
