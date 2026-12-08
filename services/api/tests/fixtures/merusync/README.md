# MeruSync Book Now fixture (WIZ-49)

`get_available_rooms.json` is a response from
`POST https://app.merusync.com/booknow/Home/GetAvailableRooms` for Grand Beach Villa
(SupplierId 12358), ArrivalDate 2026-12-14, DepartureDate 2026-12-21, recorded on 2026-12-08
from the Book Now page in a browser (the cloud sandbox can't reach app.merusync.com).

Trimmed to keep it small, with the double JSON encoding kept as MeruSync sends it:

- room descriptions, facilities, media, promotions and rate-plan add-ons were dropped, and
  only the room fields the parser reads (plus a few neighbours) were kept;
- of the InvoiceAddons rows, every "Accommodation" row was kept and one each of
  "Extra Person Charges", "Extra charges" and "Discount" (all 0.00);
- no guest data is in the response.

What it shows: Room 3 booked 16 to 18 Dec, Room 4 14 to 17, Room 5 16 to 18, Room 6 on 14,
17 and 18 (booked without a stop-sell), Room 7 18 to 20, and a Full House booking on 20 Dec
that zeroes Rooms 1 to 6. Room 1 is 2,596 INR a night on weekdays and 3,432 on 18 and 19 Dec.
