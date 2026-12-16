import 'package:flutter/foundation.dart';

/// GET /mobile/release (Terraform/api-gateway-app-release.tf): the published
/// APK's metadata, for signed-in users only. With ?src= it also returns a
/// presigned download URL for that exact build, valid for a few minutes, so
/// a link is fetched right before each download.
const appReleaseRoute = '/mobile/release';

/// Where a download starts, logged with the signed-in user for the
/// dashboard's download widgets.
enum DownloadSource { web, update }

/// The installed build's versionCode, passed by mobile_hosting.yml as
/// --dart-define=APP_VERSION_CODE; 0 in a local build.
const appVersionCode = int.fromEnvironment('APP_VERSION_CODE');

/// Every request the Android app makes sends this. predict-read logs it per
/// signed-in request, which is how the dashboard tells app users and their
/// installed version apart from the website.
const androidAppUserAgent = 'SportsPredictor-Android/$appVersionCode (Linux; Android)';

/// The published APK, as GET /mobile/release returns it.
class AppRelease {
  const AppRelease({
    required this.versionCode,
    required this.versionName,
    required this.sha256,
    this.sizeBytes,
    this.notes,
    this.downloadUrl,
  });

  final int versionCode;
  final String versionName;
  final String sha256;
  final int? sizeBytes;
  final String? notes;

  /// Only on a ?src= response.
  final String? downloadUrl;

  String get label => 'v$versionName ($versionCode)';

  /// Null unless the body carries the release fields.
  static AppRelease? fromJson(Object? json) {
    if (json is! Map) return null;
    final versionCode = json['versionCode'];
    final versionName = json['versionName'];
    final sha256 = json['sha256'];
    if (versionCode is! int || versionName is! String || sha256 is! String) return null;
    final notes = json['notes'];
    final sizeBytes = json['sizeBytes'];
    final downloadUrl = json['downloadUrl'];
    return AppRelease(
      versionCode: versionCode,
      versionName: versionName,
      sha256: sha256,
      sizeBytes: sizeBytes is int ? sizeBytes : null,
      notes: notes is String && notes.isNotEmpty ? notes : null,
      downloadUrl: downloadUrl is String && downloadUrl.startsWith('https://') ? downloadUrl : null,
    );
  }
}

/// "17.8 MB"
String formatMegabytes(int bytes) => '${(bytes / (1024 * 1024)).toStringAsFixed(1)} MB';

/// A signed-in JSON GET against the API: ApiClient.get in the app, the
/// background job's own token-reading client in its isolate.
typedef JsonGet = Future<Object?> Function(String path, {Map<String, String>? queryParameters});

class AppReleaseClient {
  AppReleaseClient({required JsonGet get}) : _get = get;

  final JsonGet _get;

  /// Null when nothing is published, the caller is signed out, or the
  /// request fails.
  Future<AppRelease?> fetchLatest() async {
    try {
      return AppRelease.fromJson(await _get(appReleaseRoute));
    } catch (error) {
      debugPrint('[AppReleaseClient] GET $appReleaseRoute failed: $error');
      return null;
    }
  }

  /// The release with a fresh download URL; null on any failure.
  Future<AppRelease?> downloadLink(DownloadSource source) async {
    try {
      final release = AppRelease.fromJson(await _get(appReleaseRoute, queryParameters: {'src': source.name}));
      return release?.downloadUrl == null ? null : release;
    } catch (error) {
      debugPrint('[AppReleaseClient] GET $appReleaseRoute?src=${source.name} failed: $error');
      return null;
    }
  }
}
