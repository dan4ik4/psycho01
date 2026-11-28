import '../../../core/api/api_client.dart';
import '../../../core/api/api_exception.dart';
import 'package:uuid/uuid.dart';

enum SlotStatus { free, booked, reserved, cancelled }

class SlotQuote {
  final int amountMinor;
  final String currency;
  final int durationSeconds;
  final bool testMode;

  const SlotQuote({
    required this.amountMinor,
    required this.currency,
    required this.durationSeconds,
    required this.testMode,
  });

  factory SlotQuote.fromJson(Object? json) {
    if (json is! Map) {
      throw const FormatException('Сервер не вернул стоимость сеанса');
    }
    final amount = json['amount_minor'];
    final currency = json['currency'];
    final duration = json['duration_seconds'];
    final testMode = json['test_mode'];
    if (amount is! int ||
        amount <= 0 ||
        currency != 'USD' ||
        duration is! int ||
        duration <= 0 ||
        testMode is! bool) {
      throw const FormatException('Сервер вернул неверную стоимость сеанса');
    }
    return SlotQuote(
      amountMinor: amount,
      currency: 'USD',
      durationSeconds: duration,
      testMode: testMode,
    );
  }

  String get formattedTotal => '\$${(amountMinor / 100).toStringAsFixed(2)}';

  bool matchesPrice(SlotQuote other) =>
      amountMinor == other.amountMinor &&
      currency == other.currency &&
      testMode == other.testMode;

  Map<String, dynamic> toExpectedQuote() => {
    'amount_minor': amountMinor,
    'currency': currency,
    'test_mode': testMode,
  };
}

class SlotModel {
  final String id;
  final String psychologistId;
  final DateTime startTime;
  final DateTime endTime;
  final SlotStatus status;

  SlotModel({
    required this.id,
    required this.psychologistId,
    required this.startTime,
    required this.endTime,
    required this.status,
  });

  bool get isBooked =>
      status == SlotStatus.booked || status == SlotStatus.reserved;

  factory SlotModel.fromJson(Map<String, dynamic> json) {
    return SlotModel(
      id: json['id']?.toString() ?? '',
      psychologistId: json['psychologist_id']?.toString() ?? '',
      startTime: DateTime.parse(json['start_at'].toString()).toLocal(),
      endTime: DateTime.parse(json['end_at'].toString()).toLocal(),
      status: SlotStatus.free,
    );
  }
}

class SlotsRepository {
  final ApiClient _apiClient;

  SlotsRepository({required ApiClient apiClient}) : _apiClient = apiClient;

  /// Получение доступных слотов психолога
  Future<List<SlotModel>> fetchAvailableSlots([String? psychologistId]) async {
    return apiGuard(() async {
      final response = await _apiClient.dio.get('/slots/available');
      final List data = response.data ?? [];
      return data
          .map((e) => SlotModel.fromJson(Map<String, dynamic>.from(e)))
          .toList();
    });
  }

  /// Бронирование слота
  /// В случае конфликта (409) выбрасывает ApiException с isConflict == true
  Future<Map<String, dynamic>> bookSlot(
    String slotId, {
    required SlotQuote expectedQuote,
    String? requestId,
  }) async {
    return apiGuard(() async {
      final response = await _apiClient.dio.post(
        '/slots/$slotId/book',
        data: {
          'request_id': requestId ?? const Uuid().v4(),
          'expected_quote': expectedQuote.toExpectedQuote(),
        },
      );
      if (response.data is! Map) {
        throw const FormatException('Сервер не вернул данные бронирования');
      }
      return Map<String, dynamic>.from(response.data as Map);
    });
  }

  Future<SlotQuote> fetchQuote(String slotId) => apiGuard(() async {
    final response = await _apiClient.dio.get('/billing/slots/$slotId/quote');
    return SlotQuote.fromJson(response.data);
  });

  Future<void> cancelBooking(String slotId) async {
    return apiGuard(() async {
      await _apiClient.dio.post('/slots/$slotId/cancel', data: const {});
    });
  }
}
