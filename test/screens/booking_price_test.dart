import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:god_save_this_shit_app/core/api/api_client.dart';
import 'package:god_save_this_shit_app/core/auth/token_storage.dart';
import 'package:god_save_this_shit_app/features/specialists/data/specialists_repository.dart';
import 'package:god_save_this_shit_app/screens/SpecialistSelectionScreen.dart';
import 'package:shared_preferences/shared_preferences.dart';

void main() {
  testWidgets('shows a revised total before retrying the reservation', (
    tester,
  ) async {
    const testMode = bool.fromEnvironment('OAKLE_BILLING_TEST_MODE');
    const slotId = 'chosen-slot';
    const bookingId = 'new-booking';
    const psychologistId = 'psychologist';
    final today = DateTime.now();
    final start = DateTime(today.year, today.month, today.day + 1, 12);
    final date = start.toIso8601String().split('T').first;
    final slot = {
      'id': slotId,
      'psychologist_id': psychologistId,
      'start_at': start.toUtc().toIso8601String(),
      'end_at': start
          .add(const Duration(minutes: 30))
          .toUtc()
          .toIso8601String(),
    };
    var amountMinor = 5000;
    var mockPayments = 0;
    var booked = false;
    final submittedPrices = <int>[];
    Map<String, dynamic>? confirmed;
    Map<String, dynamic> quote() => {
      'amount_minor': amountMinor,
      'currency': 'USD',
      'duration_seconds': 1800,
      'test_mode': testMode,
    };

    final dio = Dio(BaseOptions(baseUrl: 'https://oakle.test'));
    addTearDown(dio.close);
    dio.interceptors.add(
      InterceptorsWrapper(
        onRequest: (options, handler) {
          void respond(Object data) =>
              handler.resolve(Response(requestOptions: options, data: data));
          switch ('${options.method} ${options.path}') {
            case 'GET /slots/available':
              respond([slot]);
            case 'GET /slots/booked':
              respond(
                booked
                    ? [
                        {...slot, 'status': 'booked'},
                      ]
                    : [],
              );
            case 'GET /billing/slots/$slotId/quote':
              respond(quote());
            case 'POST /slots/$slotId/book':
              final expected = options.data['expected_quote'] as Map;
              expect(expected['currency'], 'USD');
              expect(expected['test_mode'], testMode);
              submittedPrices.add(expected['amount_minor'] as int);
              if (submittedPrices.length == 1) {
                amountMinor = 6000;
                handler.reject(
                  DioException(
                    requestOptions: options,
                    type: DioExceptionType.badResponse,
                    response: Response(
                      requestOptions: options,
                      statusCode: 409,
                      data: {'code': 'price_changed'},
                    ),
                  ),
                );
              } else {
                booked = !testMode;
                respond({
                  'id': bookingId,
                  'status': booked ? 'confirmed' : 'pending',
                  'quote': quote(),
                });
              }
            case 'POST /billing/mock/bookings/$bookingId/pay':
              mockPayments++;
              booked = true;
              respond({'status': 'confirmed'});
            default:
              fail('Unexpected request ${options.method} ${options.path}');
          }
        },
      ),
    );

    SharedPreferences.setMockInitialValues({});
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(800, 1000);
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    await tester.pumpWidget(
      MaterialApp(
        home: SpecialistProfileScreen(
          apiClient: ApiClient(tokenStorage: TokenStorage(), dioOverride: dio),
          specialist: Specialist.fromJson({
            'id': psychologistId,
            'first_name': 'Анна',
            'currency': 'USD',
            'hourly_price_minor': 10000,
          }),
          isFavorite: false,
          onFavoriteToggle: () {},
          onBooking: (data) => confirmed = data,
        ),
      ),
    );
    await tester.tap(find.text('ПОСМОТРЕТЬ СВОБОДНОЕ ВРЕМЯ'));
    await tester.pumpAndSettle();
    if (start.month != today.month) {
      await tester.tap(find.byIcon(Icons.chevron_right));
      await tester.pumpAndSettle();
    }
    await tester.tap(find.byKey(ValueKey('booking-day-$date')));
    await tester.pumpAndSettle();
    final confirm = find.widgetWithText(ElevatedButton, 'ПОДТВЕРДИТЬ ЗАПИСЬ');
    expect(tester.widget<ElevatedButton>(confirm).onPressed, isNull);
    await tester.tap(find.widgetWithText(ChoiceChip, '12:00 - 12:30'));
    await tester.pumpAndSettle();
    expect(find.textContaining(r'$50.00'), findsOneWidget);

    await tester.tap(confirm);
    await tester.pumpAndSettle();
    expect(find.textContaining(r'$60.00'), findsOneWidget);
    expect(submittedPrices, [5000]);
    expect(mockPayments, 0);
    expect(confirmed, isNull);

    await tester.tap(confirm);
    await tester.pumpAndSettle();
    expect(submittedPrices, [5000, 6000]);
    expect(mockPayments, testMode ? 1 : 0);
    expect(confirmed?['slot_id'], slotId);
    await tester.pump(const Duration(seconds: 4));
  });
}
