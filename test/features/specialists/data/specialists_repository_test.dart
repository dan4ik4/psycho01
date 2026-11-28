import 'package:flutter_test/flutter_test.dart';
import 'package:god_save_this_shit_app/features/specialists/data/specialists_repository.dart';

void main() {
  group('Specialist.fromJson', () {
    test('shows the client hourly estimate, including fees', () {
      final specialist = Specialist.fromJson({
        'id': 'psychologist-id',
        'first_name': 'Анна',
        'last_name': 'Иванова',
        'hourly_price_minor': 12500,
        'hourly_net_minor': 10000,
        'currency': 'USD',
        'average_rating': 4.5,
      });

      expect(specialist.name, 'Анна Иванова');
      expect(specialist.priceUsdPerHour, 125);
      expect(specialist.price, '\$125.00 / час');
      expect(specialist.rating, 4.5);
    });

    test('does not use the net hourly rate as the client price', () {
      final specialist = Specialist.fromJson({
        'id': 'psychologist-id',
        'hourly_net_minor': 5000,
        'currency': 'USD',
      });

      expect(specialist.priceUsdPerHour, isNull);
      expect(specialist.price, '—');
    });

    test('does not show an hourly USD estimate for another currency', () {
      final specialist = Specialist.fromJson({
        'id': 'psychologist-id',
        'hourly_price_minor': 1250,
        'currency': 'RUB',
      });

      expect(specialist.priceUsdPerHour, isNull);
      expect(specialist.price, '—');
    });
  });
}
