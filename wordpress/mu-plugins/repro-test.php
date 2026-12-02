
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

// Record every webhook status transition with WooCommerce's own timestamp, so
// the report shows when Woo disabled it and when it was manually reactivated
// without relying on the runner's clock.
function record_webhook_status_transition( $webhook_id ) {
    $webhook = wc_get_webhook( (int) $webhook_id );

    if ( ! $webhook ) {
        return;
    }

    $status = $webhook->get_status();
    $events = get_option( 'woocommerce_webhook_status_transitions', [] );
    $events = is_array( $events ) ? $events : [];
    $last   = end( $events );

    if ( is_array( $last ) && ( $last['status'] ?? '' ) === $status ) {
        return;
    }

    $events[] = [
        'timestamp'     => gmdate( 'c' ),
        'webhook_id'    => (int) $webhook_id,
        'status'        => $status,
        'failure_count' => (int) $webhook->get_failure_count(),
    ];

    if ( count( $events ) > 50 ) {
        $events = array_slice( $events, -50 );
    }

    update_option( 'woocommerce_webhook_status_transitions', $events, false );
}
add_action( 'woocommerce_new_webhook', 'record_webhook_status_transition' );
add_action( 'woocommerce_webhook_updated', 'record_webhook_status_transition' );

// Record the HTTP response each webhook delivery receives so the runner can
// report exactly what WooCommerce got back, including the response body.
add_action(
    'woocommerce_webhook_delivery',
    function ( $http_args, $response, $duration, $arg, $webhook_id ) {
        if ( is_wp_error( $response ) ) {
            $code    = (string) $response->get_error_code();
            $message = $response->get_error_message();
            $body    = '';
        } else {
            $code    = (int) wp_remote_retrieve_response_code( $response );
            $message = (string) wp_remote_retrieve_response_message( $response );
            $body    = (string) wp_remote_retrieve_body( $response );
        }

        if ( $arg instanceof WC_Order ) {
            $order_id = $arg->get_id();
        } elseif ( is_object( $arg ) && method_exists( $arg, 'get_id' ) ) {
            $order_id = (int) $arg->get_id();
        } elseif ( is_array( $arg ) && isset( $arg['id'] ) ) {
            $order_id = (int) $arg['id'];
        } elseif ( is_numeric( $arg ) ) {
            $order_id = (int) $arg;
        } else {
            $order_id = 0;
        }

        $webhook = wc_get_webhook( (int) $webhook_id );
        $order   = $order_id ? wc_get_order( $order_id ) : false;

        $events   = get_option( 'woocommerce_webhook_delivery_events', [] );
        $events   = is_array( $events ) ? $events : [];
        $events[] = [
            'timestamp'      => gmdate( 'c' ),
            'webhook_id'     => (int) $webhook_id,
            'order_id'       => $order_id ?: null,
            'order_status'   => $order ? $order->get_status() : null,
            'webhook_status' => $webhook ? $webhook->get_status() : null,
            'failure_count'  => $webhook ? (int) $webhook->get_failure_count() : null,
            'topic'          => $http_args['headers']['X-WC-Webhook-Topic'] ?? '',
            'delivery_id' => $http_args['headers']['X-WC-Webhook-Delivery-ID'] ?? '',
            'url'         => $webhook ? $webhook->get_delivery_url() : '',
            'duration'    => round( (float) $duration, 3 ),
            'code'        => $code,
            'message'     => $message,
            'body'        => mb_substr( $body, 0, 1000 ),
        ];

        if ( count( $events ) > 200 ) {
            $events = array_slice( $events, -200 );
        }

        update_option( 'woocommerce_webhook_delivery_events', $events, false );
    },
    10,
    5
);
