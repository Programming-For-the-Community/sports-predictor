import 'package:cronet_http/cronet_http.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/io_client.dart';
import 'package:front_end/core/api/platform_http_client.dart';

void main() {
  test('off Android the app uses the dart:io client, not Cronet', () {
    final client = platformHttpClient();
    addTearDown(client.close);

    expect(client, isA<IOClient>());
    expect(client, isNot(isA<CronetClient>()));
  });
}
