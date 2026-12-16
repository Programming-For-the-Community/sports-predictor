import 'dart:async';
import 'dart:convert';

import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_riverpod/legacy.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../data/last_known_cache.dart';
import '../mobile/app_shell.dart';
import 'cognito_auth_client.dart';
import 'token_store.dart';

const _lastActivityPrefsKey = 'last_activity_at';
const _sessionRenewedAtPrefsKey = 'session_renewed_at';

/// How long the website's refresh token lasts from the password sign-in --
/// refresh_token_validity on the web Cognito client
/// (Terraform/cognito-app-client.tf).
const sessionLifetime = Duration(days: 30);

/// The Android app signs out after this long without being opened. Cognito
/// can't expire a session on inactivity (a rotated refresh token keeps the
/// first sign-in's expiry), so the mobile client's refresh token is long-lived
/// and this is checked here. Only foreground use counts: launches, resumes,
/// taps and the app's own API calls; widget and background refreshes don't.
const appInactivityTtl = Duration(days: 30);

/// True once the app hasn't been used in the foreground for appInactivityTtl
/// (false when no use was ever recorded). Also read by background_checks.dart,
/// which then stops refreshing so an unused app's widgets go quiet.
bool appUnusedTooLong(SharedPreferences prefs) {
  final lastActivity = DateTime.tryParse(prefs.getString(_lastActivityPrefsKey) ?? '');
  return lastActivity != null && DateTime.now().isAfter(lastActivity.add(appInactivityTtl));
}

/// Records that sessionLifetime restarted now: a password sign-in, or a
/// rotated refresh token (here or in background_checks.dart).
Future<void> markSessionRenewed(SharedPreferences prefs) =>
    prefs.setString(_sessionRenewedAtPrefsKey, DateTime.now().toIso8601String());

/// How often the Android app rotates its refresh token to keep
/// sessionLifetime rolling. A launch or resume sooner than this keeps the
/// current tokens unless the ID token is near expiry.
const renewalInterval = Duration(hours: 24);

/// A forced refresh this soon after the last one would get the same tokens
/// back, so the current ones are returned instead.
const _forcedRefreshCooldown = Duration(seconds: 30);

/// How long the website tolerates zero authenticated activity before
/// forcing a fresh login, independent of whether the refresh token itself
/// is still valid. Not enforced in the Android app (rollingSession).
const inactivityTtl = Duration(minutes: 30);

/// How often recordActivity actually writes -- see its own docstring.
const _recordActivityThrottle = Duration(seconds: 30);

sealed class AuthState {}

/// App just started -- restoring a persisted session hasn't finished yet.
/// go_router's redirect treats this the same as unauthenticated (no route
/// decision should be made off a stale/incomplete state).
class AuthInitial extends AuthState {}

class AuthUnauthenticated extends AuthState {}

/// Admin-created users land here on first login.
class AuthNeedsNewPassword extends AuthState {
  AuthNeedsNewPassword(this.session, this.username);
  final String session;
  final String username;
}

class AuthAuthenticated extends AuthState {
  AuthAuthenticated(this.tokens);
  final CognitoTokens tokens;
}

class AuthRepository extends StateNotifier<AuthState> {
  AuthRepository({CognitoAuthClient? authClient, SharedPreferences? prefs, TokenStore? tokenStore, this.rollingSession = false})
      : _authClient = authClient ?? CognitoAuthClient(),
        _prefs = prefs,
        _tokenStore = tokenStore,
        super(AuthInitial()) {
    _restoreSession();
  }

  final CognitoAuthClient _authClient;
  SharedPreferences? _prefs;
  TokenStore? _tokenStore;

  /// The Android app's session: no inactivityTtl, the refresh token is
  /// rotated on a launch or resume once per renewalInterval (renewSession)
  /// so sessionLifetime rolls, and only Cognito rejecting the refresh token signs the user
  /// out -- a failed network call keeps the session.
  final bool rollingSession;

  // Resolves once _restoreSession's very first pass finishes (regardless of
  // outcome). getValidIdToken awaits this before ever reading `state` --
  // without it, a page that builds and fetches immediately on a browser
  // refresh (go_router stays on the already-deep-linked URL while state is
  // AuthInitial, it doesn't wait) would call getValidIdToken while restore
  // is still reading SharedPreferences/refreshing a token, throwing "No
  // authenticated session" even for a genuinely still-valid session.
  final Completer<void> _restored = Completer<void>();

  Future<SharedPreferences> get _prefsInstance async => _prefs ??= await SharedPreferences.getInstance();

  Future<TokenStore> get _tokens async => _tokenStore ??= PrefsTokenStore(await _prefsInstance);

  Future<void> _restoreSession() async {
    final raw = await (await _tokens).read();
    if (raw == null) {
      state = AuthUnauthenticated();
      _restored.complete();
      return;
    }

    // Checked before even attempting a refresh -- no point refreshing a
    // session inactivityTtl is about to invalidate anyway.
    if (await _isInactive()) {
      await _clear();
      state = AuthUnauthenticated();
      _restored.complete();
      return;
    }

    var tokens = CognitoTokens.fromJson(jsonDecode(raw) as Map<String, dynamic>);
    if (tokens.isNearExpiry || await _renewalDue()) {
      try {
        tokens = await _refresh(tokens);
      } catch (error) {
        if (!_signsOut(error)) {
          await _touchActivity();
          state = AuthAuthenticated(tokens);
          _restored.complete();
          return;
        }
        await _clear();
        state = AuthUnauthenticated();
        _restored.complete();
        return;
      }
    }
    await _touchActivity();
    state = AuthAuthenticated(tokens);
    _restored.complete();
  }

  Future<void> login({required String username, required String password}) async {
    final result = await _authClient.initiateAuth(username: username, password: password);
    await _applyResult(result);
  }

  Future<void> respondToNewPassword(String newPassword) async {
    final current = state;
    if (current is! AuthNeedsNewPassword) {
      throw StateError('respondToNewPassword called outside the NEW_PASSWORD_REQUIRED challenge');
    }
    final result = await _authClient.respondToNewPasswordChallenge(
      username: current.username,
      newPassword: newPassword,
      session: current.session,
    );
    await _applyResult(result);
  }

  Future<void> _applyResult(CognitoAuthResult result) async {
    switch (result) {
      case CognitoAuthSuccess(:final tokens):
        await _persist(tokens);
        await markSessionRenewed(await _prefsInstance);
        await _touchActivity();
        state = AuthAuthenticated(tokens);
      case CognitoNewPasswordRequired(:final session, :final username):
        state = AuthNeedsNewPassword(session, username);
    }
  }

  /// Called by ApiClient before every request -- refreshes proactively
  /// within ~60s of expiry rather than waiting for a 401. If the refresh
  /// token itself has expired or been revoked, transitions to
  /// AuthUnauthenticated instead of leaving the caller to surface a raw
  /// exception; app_router's redirect listens to this state and bounces to
  /// /login as soon as it changes.
  ///
  /// Returns the ID token, not the access token -- API Gateway's
  /// COGNITO_USER_POOLS authorizer expects an ID token for methods with no
  /// authorization_scopes configured.
  ///
  /// forceRefresh skips the isNearExpiry check -- ApiClient's 401-retry
  /// path needs this: a token can be rejected server-side while still
  /// looking fresh by its own local expiresAt. Within _forcedRefreshCooldown
  /// of the last refresh the current token is returned instead.
  Future<String> getValidIdToken({bool forceRefresh = false}) async {
    await _restored.future;
    final current = state;
    if (current is! AuthAuthenticated) {
      throw StateError('No authenticated session');
    }
    // Checked before the normal near-expiry refresh below so a session
    // that's merely idle-too-long gets bounced to a fresh login even when
    // its token technically still has time left on the clock.
    if (await _isInactive()) {
      await _clear();
      state = AuthUnauthenticated();
      throw StateError('Session expired after ${rollingSession ? appInactivityTtl : inactivityTtl} of inactivity');
    }
    await _touchActivity();
    if (forceRefresh ? _refreshedRecently : !current.tokens.isNearExpiry) {
      return current.tokens.idToken;
    }
    try {
      final refreshed = await _refresh(current.tokens);
      state = AuthAuthenticated(refreshed);
      return refreshed.idToken;
    } catch (error) {
      if (_signsOut(error)) {
        await _clear();
        state = AuthUnauthenticated();
      }
      rethrow;
    }
  }

  /// Android app: called on every return to the foreground (app.dart).
  /// Rotates the refresh token, restarting sessionLifetime, at most once per
  /// renewalInterval or when the ID token is near expiry.
  Future<void> renewSession() async {
    if (!rollingSession) return;
    await _restored.future;
    final current = state;
    if (current is! AuthAuthenticated) return;
    if (await _isInactive()) {
      await logout();
      return;
    }
    if (!current.tokens.isNearExpiry && !await _renewalDue()) return;
    try {
      state = AuthAuthenticated(await _refresh(current.tokens));
    } catch (error) {
      if (_signsOut(error)) await logout();
    }
  }

  /// One rotation at a time. Every request near expiry and renewSession can
  /// ask at once; each rotating the same refresh token leaves Cognito
  /// honouring a different one than whichever is written last.
  Future<CognitoTokens> _refresh(CognitoTokens current) =>
      _refreshing ??= _rotate(current).whenComplete(() => _refreshing = null);

  Future<CognitoTokens>? _refreshing;
  DateTime? _refreshedAt;

  bool get _refreshedRecently {
    final at = _refreshedAt;
    return at != null && DateTime.now().difference(at) < _forcedRefreshCooldown;
  }

  /// True when the rolling session was last renewed renewalInterval ago or
  /// more, or never recorded. Reloaded first: background_checks.dart renews
  /// from its own isolate.
  Future<bool> _renewalDue() async {
    if (!rollingSession) return false;
    final prefs = await _prefsInstance;
    await prefs.reload();
    final renewedAt = DateTime.tryParse(prefs.getString(_sessionRenewedAtPrefsKey) ?? '');
    return renewedAt == null || DateTime.now().difference(renewedAt) >= renewalInterval;
  }

  Future<CognitoTokens> _rotate(CognitoTokens current) async {
    var refreshToken = current.refreshToken;
    if (rollingSession) {
      // background_checks.dart may have rotated it since this isolate last
      // read the store; the old one stops working after Cognito's grace period.
      refreshToken = await _storedRefreshToken() ?? refreshToken;
    }
    CognitoTokens refreshed;
    try {
      refreshed = await _authClient.refresh(refreshToken);
    } on CognitoException catch (error) {
      // The background job can rotate the stored token mid-request.
      final stored = rollingSession && error.type == refreshTokenReuseError ? await _storedRefreshToken() : null;
      if (stored == null || stored == refreshToken) rethrow;
      refreshToken = stored;
      refreshed = await _authClient.refresh(refreshToken);
    }
    _refreshedAt = DateTime.now();
    await _persist(refreshed);
    if (refreshed.refreshToken != refreshToken) await markSessionRenewed(await _prefsInstance);
    return refreshed;
  }

  Future<String?> _storedRefreshToken() async {
    final stored = await (await _tokens).read();
    return stored == null ? null : CognitoTokens.fromJson(jsonDecode(stored) as Map<String, dynamic>).refreshToken;
  }

  /// Web signs out on any failed refresh; the rolling session only when
  /// Cognito rejects the refresh token itself (expired, revoked, or already
  /// rotated away).
  bool _signsOut(Object error) =>
      !rollingSession ||
      (error is CognitoException && (error.type == 'NotAuthorizedException' || error.type == refreshTokenReuseError));

  Future<void> logout() async {
    await _clear();
    state = AuthUnauthenticated();
  }

  /// When the current sign-in ends if the app isn't opened again: the last
  /// foreground use plus appInactivityTtl. Null when not signed in or no use
  /// was recorded yet.
  Future<DateTime?> sessionExpiresAt() async {
    if (state is! AuthAuthenticated) return null;
    final key = rollingSession ? _lastActivityPrefsKey : _sessionRenewedAtPrefsKey;
    final lifetime = rollingSession ? appInactivityTtl : sessionLifetime;
    final raw = (await _prefsInstance).getString(key);
    if (raw == null) return null;
    return DateTime.parse(raw).add(lifetime);
  }

  Future<void> _persist(CognitoTokens tokens) async {
    await (await _tokens).write(jsonEncode(tokens.toJson()));
  }

  Future<void> _clear() async {
    await (await _tokens).delete();
    final prefs = await _prefsInstance;
    await prefs.remove(_lastActivityPrefsKey);
    await prefs.remove(_sessionRenewedAtPrefsKey);
    await LastKnownStore.clearLastKnown(prefs);
  }

  Future<void> _touchActivity() async {
    final prefs = await _prefsInstance;
    await prefs.setString(_lastActivityPrefsKey, DateTime.now().toIso8601String());
  }

  /// Called by app.dart's app-shell pointer listener on any real user
  /// interaction (tap, drag, scroll) -- makes inactivityTtl track actual
  /// usage instead of just API-call cadence.
  ///
  /// Throttled to once per _recordActivityThrottle, checked against the
  /// same persisted timestamp _isInactive reads, since a drag/scroll
  /// gesture fires pointer-move events many times a second. No-ops while
  /// unauthenticated.
  Future<void> recordActivity() async {
    if (state is! AuthAuthenticated) return;
    final prefs = await _prefsInstance;
    final raw = prefs.getString(_lastActivityPrefsKey);
    if (raw != null && DateTime.now().difference(DateTime.parse(raw)) < _recordActivityThrottle) return;
    await _touchActivity();
  }

  /// False when no activity has ever been recorded -- treated as active
  /// rather than instantly expiring the session.
  Future<bool> _isInactive() async {
    final prefs = await _prefsInstance;
    if (rollingSession) return appUnusedTooLong(prefs);
    final raw = prefs.getString(_lastActivityPrefsKey);
    if (raw == null) return false;
    final lastActivity = DateTime.parse(raw);
    return DateTime.now().isAfter(lastActivity.add(inactivityTtl));
  }
}

/// Whether the signed-in user is in the Cognito admins group. Recomputed
/// whenever the tokens change, so a refresh picks up a group change.
final isAdminProvider = Provider<bool>((ref) {
  final auth = ref.watch(authRepositoryProvider);
  return auth is AuthAuthenticated && auth.tokens.isAdmin;
});

final authRepositoryProvider = StateNotifierProvider<AuthRepository, AuthState>((ref) {
  if (ref.read(appShellProvider) == AppShell.androidApp) {
    return AuthRepository(
      authClient: CognitoAuthClient(rotateRefreshTokens: true),
      tokenStore: SecureTokenStore(),
      rollingSession: true,
    );
  }
  return AuthRepository();
});
