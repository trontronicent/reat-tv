package ch.reat.tv;

import android.content.Context;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.media3.common.PlaybackException;
import androidx.media3.datasource.HttpDataSource;

/**
 * Translates Media3 PlaybackException error codes (and HTTP status causes) into
 * localized, human-readable descriptions while keeping the technical error code visible.
 */
final class PlaybackErrors {

    private PlaybackErrors() {}

    @NonNull
    static String describe(@NonNull Context ctx, @Nullable PlaybackException error) {
        if (error == null) {
            return ctx.getString(R.string.err_unknown);
        }

        String codeName = error.getErrorCodeName();
        String desc = descriptionFor(ctx, error);
        return desc + "\n[" + codeName + "]";
    }

    @NonNull
    private static String descriptionFor(@NonNull Context ctx, @NonNull PlaybackException error) {
        HttpDataSource.InvalidResponseCodeException httpErr = findHttpError(error);
        if (httpErr != null) {
            int code = httpErr.responseCode;
            if (code == 401 || code == 403) {
                return ctx.getString(R.string.err_http_forbidden, code);
            }
            if (code == 404 || code == 410) {
                return ctx.getString(R.string.err_http_not_found, code);
            }
            if (code == 408) {
                return ctx.getString(R.string.err_http_timeout, code);
            }
            if (code == 429) {
                return ctx.getString(R.string.err_http_too_many, code);
            }
            if (code >= 500 && code <= 599) {
                return ctx.getString(R.string.err_http_server, code);
            }
            return ctx.getString(R.string.err_http_other, code);
        }

        switch (error.errorCode) {
            case PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_FAILED:
                return ctx.getString(R.string.err_io_network_failed);
            case PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_TIMEOUT:
                return ctx.getString(R.string.err_io_network_timeout);
            case PlaybackException.ERROR_CODE_IO_INVALID_HTTP_CONTENT_TYPE:
                return ctx.getString(R.string.err_io_bad_content_type);
            case PlaybackException.ERROR_CODE_IO_BAD_HTTP_STATUS:
                return ctx.getString(R.string.err_io_bad_http);
            case PlaybackException.ERROR_CODE_IO_FILE_NOT_FOUND:
                return ctx.getString(R.string.err_io_not_found);
            case PlaybackException.ERROR_CODE_IO_NO_PERMISSION:
                return ctx.getString(R.string.err_io_no_permission);
            case PlaybackException.ERROR_CODE_IO_CLEARTEXT_NOT_PERMITTED:
                return ctx.getString(R.string.err_io_cleartext);
            case PlaybackException.ERROR_CODE_IO_READ_POSITION_OUT_OF_RANGE:
                return ctx.getString(R.string.err_io_range);
            case PlaybackException.ERROR_CODE_IO_UNSPECIFIED:
                return ctx.getString(R.string.err_io_generic);

            case PlaybackException.ERROR_CODE_PARSING_CONTAINER_MALFORMED:
                return ctx.getString(R.string.err_parse_container);
            case PlaybackException.ERROR_CODE_PARSING_MANIFEST_MALFORMED:
                return ctx.getString(R.string.err_parse_manifest);
            case PlaybackException.ERROR_CODE_PARSING_CONTAINER_UNSUPPORTED:
            case PlaybackException.ERROR_CODE_PARSING_MANIFEST_UNSUPPORTED:
                return ctx.getString(R.string.err_parse_unsupported);

            case PlaybackException.ERROR_CODE_BEHIND_LIVE_WINDOW:
                return ctx.getString(R.string.err_behind_live);
            case PlaybackException.ERROR_CODE_TIMEOUT:
                return ctx.getString(R.string.err_timeout);

            case PlaybackException.ERROR_CODE_DECODER_INIT_FAILED:
                return ctx.getString(R.string.err_decoder_init);
            case PlaybackException.ERROR_CODE_DECODER_QUERY_FAILED:
                return ctx.getString(R.string.err_decoder_query);
            case PlaybackException.ERROR_CODE_DECODING_FAILED:
                return ctx.getString(R.string.err_decoding_failed);
            case PlaybackException.ERROR_CODE_DECODING_FORMAT_EXCEEDS_CAPABILITIES:
                return ctx.getString(R.string.err_decoding_exceeds);
            case PlaybackException.ERROR_CODE_DECODING_FORMAT_UNSUPPORTED:
                return ctx.getString(R.string.err_decoding_unsupported);

            case PlaybackException.ERROR_CODE_AUDIO_TRACK_INIT_FAILED:
            case PlaybackException.ERROR_CODE_AUDIO_TRACK_WRITE_FAILED:
            case PlaybackException.ERROR_CODE_AUDIO_TRACK_OFFLOAD_WRITE_FAILED:
            case PlaybackException.ERROR_CODE_AUDIO_TRACK_OFFLOAD_INIT_FAILED:
                return ctx.getString(R.string.err_audio_track);

            default:
                if (error.errorCode >= PlaybackException.ERROR_CODE_DRM_UNSPECIFIED
                        && error.errorCode < 7000) {
                    return ctx.getString(R.string.err_drm);
                }
                Throwable cause = error.getCause();
                if (cause != null && cause.getMessage() != null && !cause.getMessage().isEmpty()) {
                    String m = cause.getMessage();
                    return m.length() > 140 ? m.substring(0, 140) + "…" : m;
                }
                return ctx.getString(R.string.err_unknown);
        }
    }

    @Nullable
    private static HttpDataSource.InvalidResponseCodeException findHttpError(@NonNull Throwable t) {
        Throwable cur = t;
        for (int i = 0; i < 6 && cur != null; i++) {
            if (cur instanceof HttpDataSource.InvalidResponseCodeException) {
                return (HttpDataSource.InvalidResponseCodeException) cur;
            }
            cur = cur.getCause();
        }
        return null;
    }
}
