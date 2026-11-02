FROM wordpress:7.1.2

ARG WOOCOMMERCE_VERSION=11.2.1

RUN apt-get update \
	&& apt-get install -y --no-install-recommends curl unzip \
	&& curl -fsSL "https://downloads.wordpress.org/plugin/woocommerce.${WOOCOMMERCE_VERSION}.zip" -o /tmp/woocommerce.zip \
	&& unzip -q /tmp/woocommerce.zip -d /usr/src/wordpress/wp-content/plugins \
	&& rm -rf /var/lib/apt/lists/* /tmp/woocommerce.zip

COPY mu-plugins/repro-test.php /usr/src/wordpress/wp-content/mu-plugins/repro-test.php
	
