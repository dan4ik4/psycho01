import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:god_save_this_shit_app/features/calls/data/call_presence_reporter.dart';

void main() {
  testWidgets('keeps reconnects and delayed leaves in separate intervals', (
    tester,
  ) async {
    final dio = Dio(BaseOptions(baseUrl: 'https://oakle.test'));
    addTearDown(dio.close);
    final requests = <RequestOptions>[];
    dio.interceptors.add(
      InterceptorsWrapper(
        onRequest: (request, handler) {
          requests.add(request);
          handler.resolve(Response(requestOptions: request, statusCode: 204));
        },
      ),
    );
    final reporter = CallPresenceReporter(
      dio: dio,
      slotId: 'slot',
      bookingEventId: 'current-booking',
    );

    reporter.connected();
    reporter.connected();
    await tester.pump(const Duration(milliseconds: 1));
    expect(requests, hasLength(1));
    expect(requests.single.path, '/calls/slot/connected');
    expect(requests.single.data['booking_event_id'], 'current-booking');
    final firstId = requests.single.data['connection_id'];
    await tester.pump(const Duration(seconds: 10));
    expect(requests.last.data['connection_id'], firstId);
    expect(requests, hasLength(2));

    final disconnected = reporter.disconnected(connectionLost: true);
    reporter.connected();
    await tester.pump(const Duration(milliseconds: 1));
    await disconnected;
    final previousLeave = requests.singleWhere(
      (request) => request.path == '/calls/slot/leave',
    );
    expect(previousLeave.data['connection_id'], firstId);
    expect(previousLeave.data['connection_lost'], true);
    final secondJoin = requests
        .where((request) => request.path.endsWith('/connected'))
        .last;
    final secondId = secondJoin.data['connection_id'];
    expect(secondId, isNot(firstId));

    final left = reporter.disconnected();
    await tester.pump(const Duration(milliseconds: 1));
    await left;
    expect(requests.last.data['connection_id'], secondId);
    final count = requests.length;
    await tester.pump(const Duration(seconds: 30));
    expect(requests, hasLength(count));
  });
}
