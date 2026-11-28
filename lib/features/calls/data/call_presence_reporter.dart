import 'dart:async';

import 'package:dio/dio.dart';
import 'package:uuid/uuid.dart';

class CallPresenceReporter {
  CallPresenceReporter({
    required this.dio,
    required this.slotId,
    required this.bookingEventId,
  });

  final Dio dio;
  final String slotId;
  final String bookingEventId;
  static const _heartbeatInterval = Duration(seconds: 10);
  static const _requestTimeout = Duration(seconds: 4);

  _Connection? _active;
  Timer? _heartbeat;

  void connected() {
    if (_active != null) return;
    final connection = _Connection();
    _active = connection;
    _report(connection);
    _heartbeat = Timer.periodic(_heartbeatInterval, (_) => _report(connection));
  }

  Future<void> disconnected({bool connectionLost = false}) async {
    _heartbeat?.cancel();
    _heartbeat = null;
    final connection = _active;
    _active = null;
    if (connection == null) return;
    // Finish an already sent report before sending the leave for that ID.
    await connection.pending;
    try {
      await dio.post(
        '/calls/$slotId/leave',
        data: {
          ..._payload(connection),
          if (connectionLost) 'connection_lost': true,
        },
        options: _options(),
      );
    } on DioException {
      // The server can close the interval at the last confirmed report.
    }
  }

  void _report(_Connection connection) {
    if (connection.pending != null) return;
    connection.pending = _postPresence(connection).whenComplete(() {
      connection.pending = null;
    });
  }

  Future<void> _postPresence(_Connection connection) async {
    try {
      await dio.post(
        '/calls/$slotId/connected',
        data: _payload(connection),
        options: _options(),
      );
    } on DioException catch (error) {
      final body = error.response?.data;
      if (identical(_active, connection) &&
          error.response?.statusCode == 409 &&
          body is Map &&
          body['code'] == 'call_presence_expired') {
        // The next report starts a fresh interval, without filling the gap.
        connection.id = const Uuid().v4();
      }
    }
  }

  Map<String, String> _payload(_Connection connection) => {
    'booking_event_id': bookingEventId,
    'connection_id': connection.id,
  };

  Options _options() => Options(
    connectTimeout: _requestTimeout,
    sendTimeout: _requestTimeout,
    receiveTimeout: _requestTimeout,
  );
}

class _Connection {
  String id = const Uuid().v4();
  Future<void>? pending;
}
