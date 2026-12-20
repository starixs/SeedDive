#import "ObjCExceptionCatch.h"

BOOL FreefallTryObjC(void (NS_NOESCAPE ^block)(void), NSError * _Nullable * _Nullable error) {
    @try {
        block();
        return YES;
    } @catch (NSException *exception) {
        if (error != NULL) {
            NSMutableDictionary *userInfo = [NSMutableDictionary dictionary];
            if (exception.reason != nil) {
                userInfo[NSLocalizedDescriptionKey] = exception.reason;
            } else if (exception.name != nil) {
                userInfo[NSLocalizedDescriptionKey] = exception.name;
            }
            if (exception.name != nil) {
                userInfo[@"NSExceptionName"] = exception.name;
            }
            *error = [NSError errorWithDomain:@"com.starixs.StarDive.ObjCException"
                                         code:1
                                     userInfo:userInfo];
        }
        return NO;
    }
}
