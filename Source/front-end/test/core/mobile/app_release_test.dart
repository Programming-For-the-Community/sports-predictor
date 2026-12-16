import 'package:flutter_test/flutter_test.dart';

import 'package:front_end/core/api/api_exception.dart';
import 'package:front_end/core/mobile/app_release.dart';

const releaseJson = <String, Object?>{
  'versionCode': 47,
  'versionName': '1.1.0',
  'sha256': 'abc123',
  'notes': 'Faster startup',
  'sizeBytes': 18979225,
};

/// A fake GET /mobile/release that records what it was asked.
class _FakeApi {
  _FakeApi(this.respond);

  final Object? Function(Map<String, String>? query) respond;
  final calls = <(String, Map<String, String>?)>[];

  Future<Object?> get(String path, {Map<String, String>? queryParameters}) async {
    calls.add((path, queryParameters));
    return respond(queryParameters);
  }
}

void main() {
  group('AppRelease.fromJson', () {
    test('reads what GET /mobile/release returns', () {
      final release = AppRelease.fromJson(releaseJson)!;

      expect(release.versionCode, 47);
      expect(release.versionName, '1.1.0');
      expect(release.sha256, 'abc123');
      expect(release.sizeBytes, 18979225);
      expect(release.notes, 'Faster startup');
      expect(release.downloadUrl, isNull);
      expect(release.label, 'v1.1.0 (47)');
    });

    test('is null without the version fields', () {
      expect(AppRelease.fromJson(null), isNull);
      expect(AppRelease.fromJson({'error': 'No release published'}), isNull);
      expect(AppRelease.fromJson({...releaseJson, 'versionCode': '47'}), isNull);
      expect(AppRelease.fromJson({...releaseJson}..remove('sha256')), isNull);
    });

    test('treats blank notes as none', () {
      expect(AppRelease.fromJson({...releaseJson, 'notes': ''})!.notes, isNull);
      expect(AppRelease.fromJson({...releaseJson, 'notes': null})!.notes, isNull);
    });

    test('keeps only an https download URL', () {
      expect(AppRelease.fromJson({...releaseJson, 'downloadUrl': 'https://bucket.s3.amazonaws.com/app.apk?sig'})!.downloadUrl, startsWith('https://'));
      expect(AppRelease.fromJson({...releaseJson, 'downloadUrl': 'http://bucket.s3.amazonaws.com/app.apk'})!.downloadUrl, isNull);
      expect(AppRelease.fromJson({...releaseJson, 'downloadUrl': 'javascript:alert(1)'})!.downloadUrl, isNull);
    });
  });

  group('AppReleaseClient', () {
    test('fetchLatest asks for the metadata only', () async {
      final api = _FakeApi((_) => releaseJson);

      final release = await AppReleaseClient(get: api.get).fetchLatest();

      expect(api.calls.single, (appReleaseRoute, null));
      expect(release?.versionCode, 47);
    });

    test('fetchLatest is null when nothing is published or the call fails', () async {
      expect(await AppReleaseClient(get: _FakeApi((_) => throw ApiException(404, 'No release published')).get).fetchLatest(), isNull);
      expect(await AppReleaseClient(get: _FakeApi((_) => throw StateError('Not signed in')).get).fetchLatest(), isNull);
    });

    test('downloadLink asks for a link tagged with its source', () async {
      final api = _FakeApi((query) => {...releaseJson, 'downloadUrl': 'https://bucket.s3.amazonaws.com/app.apk?src=${query?['src']}'});

      final link = await AppReleaseClient(get: api.get).downloadLink(DownloadSource.update);

      expect(api.calls.single.$1, appReleaseRoute);
      expect(api.calls.single.$2, {'src': 'update'});
      expect(link?.downloadUrl, endsWith('src=update'));
      expect(link?.sha256, 'abc123');
    });

    test('downloadLink is null without a URL or on failure', () async {
      expect(await AppReleaseClient(get: _FakeApi((_) => releaseJson).get).downloadLink(DownloadSource.web), isNull);
      expect(await AppReleaseClient(get: _FakeApi((_) => throw ApiException(500, 'boom')).get).downloadLink(DownloadSource.web), isNull);
    });
  });

  test('the app user agent names the app and its version', () {
    expect(androidAppUserAgent, startsWith('SportsPredictor-Android/'));
    expect(androidAppUserAgent, contains('Android)'));
  });

  test('formatMegabytes', () {
    expect(formatMegabytes(18979225), '18.1 MB');
  });
}
