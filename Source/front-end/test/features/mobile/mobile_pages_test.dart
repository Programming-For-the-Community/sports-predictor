import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_riverpod/misc.dart' show Override;
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:ota_update/ota_update.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:front_end/core/api/api_client.dart';
import 'package:front_end/core/auth/auth_repository.dart';
import 'package:front_end/core/auth/cognito_auth_client.dart';
import 'package:front_end/core/data/live_scores_repository.dart';
import 'package:front_end/core/mobile/app_release.dart';
import 'package:front_end/core/mobile/app_shell.dart';
import 'package:front_end/core/mobile/app_updates.dart';
import 'package:front_end/core/mobile/local_notifications.dart';
import 'package:front_end/core/mobile/widget_data.dart';
import 'package:front_end/core/mobile/widget_sync.dart';
import 'package:front_end/features/home/home_page.dart';
import 'package:front_end/features/mobile/settings_pages.dart';
import 'package:front_end/features/mobile/widget_setup_page.dart';

import '../../support/api_client_test_support.dart';

const _release = <String, Object?>{
  'versionCode': 47,
  'versionName': '1.1.0',
  'sha256': 'abc123def456',
  'notes': 'Faster startup',
  'sizeBytes': 18979225,
};

/// GET /mobile/release, faked: the release, plus a download URL when
/// [downloadUrl] is set and the call asks for one (?src=).
AppReleaseClient _releaseClient(Map<String, Object?> release, {String? downloadUrl, List<Map<String, String>?>? calls}) =>
    AppReleaseClient(get: (path, {queryParameters}) async {
      calls?.add(queryParameters);
      return {...release, if (queryParameters?['src'] != null && downloadUrl != null) 'downloadUrl': downloadUrl};
    });

class _QuietNotifier extends DeviceNotifier {
  var permissionRequests = 0;

  @override
  Future<void> requestPermission() async => permissionRequests++;
}

class _FakeInstaller implements AppUpdateInstaller {
  final controller = StreamController<OtaEvent>();
  var installs = 0;

  @override
  Stream<OtaEvent> install() {
    installs++;
    return controller.stream;
  }
}

class _FakeWidgetHost implements WidgetHost {
  _FakeWidgetHost({this.failRedraw = false});

  final bool failRedraw;
  final sports = <int, String>{};
  final saved = <String, Map<String, Object?>>{};
  final redrawn = <HomeWidgetKind>[];

  @override
  Future<List<({int id, HomeWidgetKind kind})>> placedWidgets() async => const [];

  @override
  Future<String?> sportFor(int widgetId) async => sports[widgetId];

  @override
  Future<void> setSport(int widgetId, String sportId) async => sports[widgetId] = sportId;

  @override
  Future<void> save(String key, Map<String, Object?> data) async => saved[key] = data;

  @override
  Future<void> redraw(HomeWidgetKind kind) async {
    if (failRedraw) throw StateError('No Widget found');
    redrawn.add(kind);
  }
}

List<Override> _overrides({
  required AppShell shell,
  Map<String, Object?> release = _release,
  AppReleaseClient? releaseClient,
  int installedCode = 41,
  DeviceNotifier? notifier,
}) =>
    [
      appShellProvider.overrideWithValue(shell),
      authRepositoryProvider.overrideWith(
        (ref) => AuthRepository(authClient: CognitoAuthClient(httpClient: MockClient((r) async => http.Response('{}', 200)))),
      ),
      liveScoresProvider.overrideWith((ref, sport) async => const {}),
      pgaLiveScoresProvider.overrideWith((ref, sport) async => const {}),
      appReleaseClientProvider.overrideWithValue(releaseClient ?? _releaseClient(release)),
      installedVersionProvider.overrideWith((ref) async => InstalledVersion(versionCode: installedCode, versionName: '1.0.0')),
      deviceNotifierProvider.overrideWithValue(notifier ?? _QuietNotifier()),
    ];

Future<void> _pump(WidgetTester tester, Widget page, List<Override> overrides) async {
  tester.view.physicalSize = const Size(400, 1600);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(ProviderScope(overrides: overrides, child: MaterialApp(home: page)));
  await tester.pumpAndSettle();
}

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  group('Home in an Android browser', () {
    testWidgets('has a Get app button that opens the install sheet', (tester) async {
      await _pump(tester, const HomePage(), _overrides(shell: AppShell.androidBrowser));

      await tester.tap(find.text('Get app'));
      await tester.pumpAndSettle();

      expect(find.text('Install on Android'), findsOneWidget);
      expect(find.text('Download APK · 18.1 MB'), findsOneWidget);
    });

    testWidgets('Download asks for a web download link and says so when none comes back', (tester) async {
      final calls = <Map<String, String>?>[];
      await _pump(tester, const HomePage(), _overrides(shell: AppShell.androidBrowser, releaseClient: _releaseClient(_release, calls: calls)));

      await tester.tap(find.text('Get app'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Download APK · 18.1 MB'));
      await tester.pumpAndSettle();

      expect(calls.last, {'src': 'web'});
      expect(find.text("Couldn't start the download. Try again."), findsOneWidget);
    });

    testWidgets('shows no button when no APK is published', (tester) async {
      await _pump(tester, const HomePage(), _overrides(shell: AppShell.androidBrowser, release: const {}));

      expect(find.text('Get app'), findsNothing);
    });
  });

  testWidgets('Home on desktop web shows neither the offer nor the update banner', (tester) async {
    await _pump(tester, const HomePage(), _overrides(shell: AppShell.web));

    expect(find.text('Get app'), findsNothing);
    expect(find.textContaining('is ready'), findsNothing);
    expect(find.text('Sign out'), findsOneWidget);
  });

  group('Home in the Android app', () {
    testWidgets('asks for notification permission and shows a pending update', (tester) async {
      final notifier = _QuietNotifier();
      await _pump(tester, const HomePage(), _overrides(shell: AppShell.androidApp, notifier: notifier));

      expect(notifier.permissionRequests, 1);
      expect(find.text('Sign out'), findsNothing);
      expect(find.byTooltip('Settings'), findsOneWidget);
      expect(find.textContaining('v1.1.0 is ready.'), findsOneWidget);
    });

    testWidgets('"Later" hides the banner for a day', (tester) async {
      await _pump(tester, const HomePage(), _overrides(shell: AppShell.androidApp));

      await tester.tap(find.text('Later'));
      await tester.pumpAndSettle();

      expect(find.textContaining('is ready'), findsNothing);
    });

    testWidgets('no banner when the installed build is current', (tester) async {
      await _pump(tester, const HomePage(), _overrides(shell: AppShell.androidApp, installedCode: 47));

      expect(find.textContaining('is ready'), findsNothing);
    });
  });

  testWidgets('Notifications page saves each sport\'s toggle', (tester) async {
    await _pump(tester, const NotificationSettingsPage(), _overrides(shell: AppShell.androidApp));

    expect(find.text('Weekly model report'.toUpperCase()), findsOneWidget);
    await tester.tap(find.byType(SwitchListTile).first);
    await tester.pumpAndSettle();

    final prefs = await SharedPreferences.getInstance();
    expect(prefs.getBool('notify_report_nfl'), isFalse);
    expect(tester.widget<SwitchListTile>(find.byType(SwitchListTile).first).value, isFalse);
  });

  group('App updates page', () {
    testWidgets('installs the pending release and reports progress', (tester) async {
      final installer = _FakeInstaller();
      await _pump(tester, const AppUpdatesPage(), [
        ..._overrides(shell: AppShell.androidApp),
        appUpdateInstallerProvider.overrideWithValue(installer),
      ]);

      expect(find.text('v1.0.0 (41)'), findsOneWidget);
      expect(find.text('v1.1.0 (47)'), findsOneWidget);
      expect(find.text('Faster startup'), findsOneWidget);

      await tester.tap(find.text('Download & install'));
      await tester.pump();
      installer.controller.add(OtaEvent(OtaStatus.DOWNLOADING, '50'));
      await tester.pump();
      expect(installer.installs, 1);
      expect(find.text('Downloading… 9.1 MB / 18.1 MB'), findsOneWidget);

      installer.controller.add(OtaEvent(OtaStatus.INSTALLING, null));
      await tester.pump();
      await tester.pump();
      expect(find.text('Opening Android\'s installer. Confirm the install there.'), findsOneWidget);
    });

    testWidgets('says so when already current', (tester) async {
      await _pump(tester, const AppUpdatesPage(), _overrides(shell: AppShell.androidApp, installedCode: 47));

      expect(find.text('You\'re on the latest version.'), findsOneWidget);
      expect(find.text('Download & install'), findsNothing);
    });
  });

  test('installStatusMessage explains a missing install permission', () {
    expect(installStatusMessage(OtaEvent(OtaStatus.PERMISSION_NOT_GRANTED_ERROR, null), null), contains('Install unknown apps'));
    expect(installStatusMessage(OtaEvent(OtaStatus.CHECKSUM_ERROR, null), null), contains('Check again'));
  });

  testWidgets('Widget setup saves the chosen sport, loads its data, and finishes configuring', (tester) async {
    final host = _FakeWidgetHost();
    var finished = false;
    final api = buildTestApiClient((request) async => http.Response(
          jsonEncode({
            'sport': 'nba',
            'season': 2026,
            'period_kind': 'week',
            'models': [
              {
                'model_name': 'win-probability',
                'version': 4,
                'kind': 'pick',
                'band_kind': 'confidence',
                'season': {'value': 0.66, 'n': 50},
                'bands': [],
              },
            ],
          }),
          200,
        ));
    await _pump(tester, const WidgetSetupPage(widgetId: 12, kind: HomeWidgetKind.accuracy), [
      ..._overrides(shell: AppShell.androidApp),
      widgetHostProvider.overrideWithValue(host),
      finishWidgetConfigureProvider.overrideWithValue(() async => finished = true),
      apiClientProvider.overrideWithValue(api),
    ]);

    await tester.tap(find.text('NBA'));
    // The spinner stays up until Android closes the configure activity.
    for (var i = 0; i < 5; i++) {
      await tester.pump(const Duration(milliseconds: 50));
    }

    expect(host.sports[12], 'nba');
    expect(host.saved['accuracy_nba']?['season_pct'], 0.66);
    expect(host.redrawn, [HomeWidgetKind.accuracy]);
    expect(finished, isTrue);
  });

  group('Widget setup offers', () {
    Future<void> pumpSetup(WidgetTester tester, HomeWidgetKind kind) => _pump(tester, WidgetSetupPage(widgetId: 5, kind: kind), [
          ..._overrides(shell: AppShell.androidApp),
          widgetHostProvider.overrideWithValue(_FakeWidgetHost()),
        ]);

    testWidgets('player props only for the sports that have them', (tester) async {
      await pumpSetup(tester, HomeWidgetKind.picksAndProps);

      expect(find.text('NFL'), findsOneWidget);
      expect(find.text('NBA'), findsOneWidget);
      expect(find.text('PGA'), findsNothing);
      expect(find.text('F1'), findsNothing);
    });

    testWidgets('the wide accuracy widget only for team sports', (tester) async {
      await pumpSetup(tester, HomeWidgetKind.accuracyWide);

      expect(find.text('NFL'), findsOneWidget);
      expect(find.text('PGA'), findsNothing);
    });
  });

  group('Widget setup when something fails', () {
    Future<({_FakeWidgetHost host, bool Function() finished})> pumpSetup(WidgetTester tester, {required bool failRedraw}) async {
      final host = _FakeWidgetHost(failRedraw: failRedraw);
      var finished = false;
      await _pump(tester, const WidgetSetupPage(widgetId: 3, kind: HomeWidgetKind.topPicks), [
        ..._overrides(shell: AppShell.androidApp),
        widgetHostProvider.overrideWithValue(host),
        finishWidgetConfigureProvider.overrideWithValue(() async => finished = true),
        apiClientProvider.overrideWithValue(buildTestApiClient((request) async => http.Response('{"error": "down"}', 502))),
      ]);
      await tester.tap(find.text('NFL'));
      for (var i = 0; i < 5; i++) {
        await tester.pump(const Duration(milliseconds: 50));
      }
      return (host: host, finished: () => finished);
    }

    testWidgets('a failed first load still saves the sport, redraws and closes', (tester) async {
      final result = await pumpSetup(tester, failRedraw: false);

      expect(result.host.sports[3], 'nfl');
      expect(result.host.saved, isEmpty);
      expect(result.host.redrawn, [HomeWidgetKind.topPicks]);
      expect(result.finished(), isTrue);
    });

    testWidgets('a failed redraw still closes instead of spinning', (tester) async {
      final result = await pumpSetup(tester, failRedraw: true);

      expect(result.finished(), isTrue);
    });
  });
}
