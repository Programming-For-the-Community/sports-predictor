import 'dart:io';

import 'package:cronet_http/cronet_http.dart';
import 'package:flutter/foundation.dart';
import 'package:http/http.dart' as http;

// One engine per isolate, shared by every client; null until first use, or
// when Cronet failed to start.
CronetEngine? _engine;
bool _engineFailed = false;

http.Client createHttpClient() {
  if (!Platform.isAndroid) return http.Client();
  final engine = _cronetEngine();
  return engine == null ? http.Client() : CronetClient.fromCronetEngine(engine);
}

CronetEngine? _cronetEngine() {
  if (_engine != null || _engineFailed) return _engine;
  try {
    _engine = CronetEngine.build(cacheMode: CacheMode.disabled);
  } catch (error) {
    _engineFailed = true;
    debugPrint('[HttpClient] Cronet unavailable, using dart:io: $error');
  }
  return _engine;
}
