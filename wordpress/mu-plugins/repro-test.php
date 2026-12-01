
<?php

add_filter( 'http_request_host_is_external', '__return_true' );

add_filter( 'http_allowed_safe_ports', function ( $ports ) {
    $ports[] = 3000;
    return $ports;
} );

add_filter( 'http_request_args', function ( $args ) {
    $args['reject_unsafe_urls'] = false;
    return $args;
} );

add_filter( 'pre_wp_mail', '__return_true' );

add_action(
        'woocommerce_webhook_disabled_due_delivery_failures',
        function ( $webhook_id ) {
            $event = [
                'event'      => 'webhook_disabled',
                'webhook_id' => (int) $webhook_id,
                'status'     => 'disabled',
                'timestamp'  => gmdate( 'c' ),
            ];

            update_option( 'woocommerce_webhook_disabled_event', $event );

            wc_get_logger()->warning(
                'Webhook automatically disabled after consecutive delivery failures.',
                array_merge( [ 'source' => 'webhook-lifecycle' ], $event )
            );
        }
    );
