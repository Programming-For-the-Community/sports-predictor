import 'package:http/http.dart' as http;

import 'platform_http_client_default.dart' if (dart.library.io) 'platform_http_client_io.dart' as platform;

/// The app's HTTP client: Cronet on Android (Chrome's network stack, which
/// offers post-quantum TLS key exchange), the package default elsewhere.
http.Client platformHttpClient() => platform.createHttpClient();
