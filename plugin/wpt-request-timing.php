<?php
/* Plugin Name: WPT Request Timing */
if ( defined( 'WP_CLI' ) && WP_CLI ) { return; }

add_action( 'shutdown', function () {
    global $wpdb, $wp_object_cache;

    // 1. Measure first, so nothing below adds to the numbers.
    $total = microtime( true ) - $_SERVER['REQUEST_TIME_FLOAT'];
    $min   = defined( 'WPT_TIMING_MIN' ) ? WPT_TIMING_MIN : 0.5;       // seconds
    $rate  = defined( 'WPT_TIMING_SAMPLE' ) ? WPT_TIMING_SAMPLE : 0;   // 0-1, share of fast requests to log
    $slow  = $total >= $min;
    if ( ! $slow && ( $rate <= 0 || mt_rand() / mt_getrandmax() > $rate ) ) { return; }

    $db   = $wpdb->wpt_db_time ?? null;   // from the db.php drop-in
    $type = wp_doing_ajax() ? 'ajax' : ( wp_doing_cron() ? 'cron'
          : ( defined( 'REST_REQUEST' ) ? 'rest' : ( is_admin() ? 'admin' : 'front' ) ) );

    $row = [
        'ts'       => gmdate( 'c' ),
        'pid'      => getmypid(),
        'method'   => $_SERVER['REQUEST_METHOD'] ?? '',
        'uri'      => $_SERVER['REQUEST_URI'] ?? '',
        'status'   => http_response_code(),
        'type'     => $type,
        'slow'     => $slow,
        'total_ms' => round( $total * 1000 ),
        'db_ms'    => $db === null ? null : round( $db * 1000 ),
        'php_ms'   => $db === null ? null : round( ( $total - $db ) * 1000 ),
        'queries'  => $wpdb->num_queries,
        'mem_mb'   => round( memory_get_peak_usage() / 1048576, 1 ),
    ];

    // Object cache: cheap property reads, per request.
    if ( wp_using_ext_object_cache() && is_object( $wp_object_cache ) ) {
        $row['oc_hits']   = $wp_object_cache->cache_hits ?? null;
        $row['oc_misses'] = $wp_object_cache->cache_misses ?? null;
        if ( method_exists( $wp_object_cache, 'info' ) ) {   // Redis Object Cache plugin
            $i = $wp_object_cache->info();
            $row['redis_calls'] = $i->calls ?? null;
            $row['redis_time']  = $i->time ?? null;          // check units on your version
        }
    }

    // 2. Send the response to the visitor; everything below runs after.
    if ( function_exists( 'fastcgi_finish_request' ) ) {
        fastcgi_finish_request();
    } elseif ( function_exists( 'litespeed_finish_request' ) ) {
        litespeed_finish_request();
    }

    // 3. OPcache health: only on slow requests (stats are shared by the whole PHP version).
    if ( $slow && function_exists( 'opcache_get_status' ) ) {
        $s = @opcache_get_status( false );   // false = skip the per-script list
        if ( is_array( $s ) ) {
            $st = $s['opcache_statistics'];
            $row['opcache'] = [
                'on'          => $s['opcache_enabled'],
                'full'        => $s['cache_full'],
                'restarting'  => $s['restart_pending'] || $s['restart_in_progress'],
                'hit_pct'     => round( $st['opcache_hit_rate'], 2 ),
                'mem_free_mb' => round( $s['memory_usage']['free_memory'] / 1048576 ),
                'wasted_pct'  => round( $s['memory_usage']['current_wasted_percentage'], 2 ),
                'keys'        => $st['num_cached_keys'] . '/' . $st['max_cached_keys'],
                'oom_restarts'  => $st['oom_restarts'],
                'hash_restarts' => $st['hash_restarts'],
                'strings_free_mb' => round( $s['interned_strings_usage']['free_memory'] / 1048576, 1 ),
            ];
        }
    }

    // 4. One append, no lock.
    $log = defined( 'WPT_TIMING_LOG' ) ? WPT_TIMING_LOG : dirname( ABSPATH ) . '/logs/wp-timing.log';
    error_log( wp_json_encode( $row, JSON_UNESCAPED_SLASHES ) . "\n", 3, $log );
}, PHP_INT_MAX );
