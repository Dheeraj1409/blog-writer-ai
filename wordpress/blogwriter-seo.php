<?php
/**
 * Plugin Name: blogwriter SEO fields
 * Description: Lets blogwriter set a post's meta description and focus keyword over the REST API, in the fields Yoast SEO and Rank Math read. With neither of them active, prints the meta description itself.
 * Version: 1.0
 *
 * WordPress has no meta description of its own, and the SEO plugins keep theirs in post meta
 * that the REST API doesn't take. This registers those fields for the REST API, writable by
 * whoever may edit the post. A must-use plugin on the local site (docker-compose.yml); on a real
 * site, upload it as a plugin. Without it, a post still publishes as a draft, its meta
 * description in the excerpt only, and blogwriter says so.
 */

const BLOGWRITER_SEO_FIELDS = array(
	'_yoast_wpseo_metadesc',
	'_yoast_wpseo_focuskw',
	'rank_math_description',
	'rank_math_focus_keyword',
);

// Late, so this registration is the one that stands if an SEO plugin registers the same keys.
add_action(
	'init',
	function () {
		foreach ( BLOGWRITER_SEO_FIELDS as $key ) {
			register_post_meta(
				'post',
				$key,
				array(
					'type'              => 'string',
					'single'            => true,
					'show_in_rest'      => true,
					'sanitize_callback' => 'sanitize_text_field',
					'auth_callback'     => function ( $allowed, $meta_key, $post_id ) {
						return current_user_can( 'edit_post', $post_id );
					},
				)
			);
		}
	},
	99
);

add_action(
	'wp_head',
	function () {
		if ( defined( 'WPSEO_VERSION' ) || class_exists( 'RankMath' ) || ! is_singular( 'post' ) ) {
			return;
		}
		$description = get_post_meta( get_queried_object_id(), '_yoast_wpseo_metadesc', true );
		if ( $description ) {
			printf( "<meta name=\"description\" content=\"%s\" />\n", esc_attr( $description ) );
		}
	},
	1
);
