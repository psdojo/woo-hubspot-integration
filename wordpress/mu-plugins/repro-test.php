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
